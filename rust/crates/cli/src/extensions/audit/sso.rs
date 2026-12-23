use super::{Inventory, Result, Sidecars, document, rows, text};
use indexmap::IndexMap;
use serde_json::{Value, json};

#[derive(Default)]
struct Organization<'data> {
    owner: &'data str,
    custom: &'data str,
    accounts: IndexMap<&'data str, Value>,
}

pub(super) fn render(
    writer: &mut impl std::io::Write,
    inventory: &[Inventory],
    errors: Vec<Value>,
    generated: &str,
) -> Result<Sidecars> {
    let mut organizations = IndexMap::new();
    for item in inventory {
        let instance = &item.payload["sso_instance"];
        if !instance.is_object() {
            continue;
        }
        let owner = text(&instance["owner_account_id"]);
        let identifier = if owner.is_empty() {
            item.org.as_str()
        } else {
            owner
        };
        let org = organizations
            .entry((!owner.is_empty(), identifier))
            .or_insert_with(Organization::default);
        let accounts = &item.payload["accounts"];
        let mut name = text(&instance["owner_account_name"]);
        if name.is_empty()
            && !owner.is_empty()
            && let Some(account) = rows(accounts).find(|account| account["account_id"] == owner)
        {
            name = text(&account["account_name"]);
        }
        if !name.is_empty() {
            org.owner = name;
        }
        let custom = text(&item.payload["organization_name"]);
        if !custom.is_empty() {
            org.custom = custom;
        }
        for account in rows(accounts) {
            let id = text(&account["account_id"]);
            let permissions = rows(&account["permission_sets"])
                .map(|permission| {
                    let assignments = |key: &str| {
                        permission[key]
                            .as_array()
                            .map(Vec::as_slice)
                            .unwrap_or_default()
                    };
                    json!({
                        "permission_set": text(&permission["permission_set"]),
                        "arn": text(&permission["arn"]),
                        "assigned_to_groups": assignments("assigned_to_groups"),
                        "assigned_to_users": assignments("assigned_to_users"),
                    })
                })
                .collect::<Vec<_>>();
            org.accounts.insert(
                id,
                json!({
                    "account_number": id,
                    "account_alias": text(&account["account_name"]),
                    "permission_sets": permissions,
                }),
            );
        }
    }
    let mut data = json!({});
    for ((has_owner, identifier), org) in organizations {
        let name = if org.custom.is_empty() {
            org.owner
        } else {
            org.custom
        };
        let label = match (has_owner, name.is_empty()) {
            (_, true) => identifier.to_owned(),
            (true, false) => format!("{name} ({identifier})"),
            _ => name.to_owned(),
        };
        let mut accounts = org.accounts.into_values().collect::<Vec<_>>();
        accounts.sort_by_cached_key(|account| text(&account["account_alias"]).to_lowercase());
        data[label] = json!({
            "generated_at": generated,
            "accounts": accounts,
        });
    }
    let template = include_str!("../../../../../../src/anvil/processors/_sso_viewer/explorer.html")
        .replacen(
            "<body>",
            "<body>\n<script>window.__SSO_DATA__ = __DATA__;</script>",
            1,
        );
    document(writer, &template, "", &Value::Null, &data)?;
    for error in &errors {
        eprintln!(
            "WARNING: SSO collection error for {} {}: {}",
            text(&error["org"]),
            text(&error["account"]),
            text(&error["error"])
        );
    }
    Ok(Sidecars {
        data: {
            let mut result = json!({"data":null,"collection_errors":errors});
            result["data"] = data;
            result
        },
        csv: None,
    })
}
