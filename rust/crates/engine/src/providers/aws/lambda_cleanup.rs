//! Cleanup of published versions, including alias handling before deletion.
use super::{
    Invocation, RegionalSession, RunResult, TaskResult,
    cleanup::{finish, selectors},
    service_error,
};
use aws_sdk_lambda::{Client, error::ProvideErrorMetadata, types::AliasRoutingConfiguration};
use serde_json::json;

pub(super) async fn run(call: &Invocation, session: &RegionalSession) -> RunResult<TaskResult> {
    let prefixes = selectors(call, "function_name_prefixes")?;
    let client = session.client(Client::new);
    let mut names = Vec::new();
    let mut pages = client.list_functions().into_paginator().send();
    while let Some(page) = pages.next().await {
        let page = page.map_err(|error| service_error("ListFunctions", error))?;
        names.extend(
            page.functions()
                .iter()
                .filter_map(|function| function.function_name())
                .filter(|name| prefixes.iter().any(|prefix| name.starts_with(prefix)))
                .map(str::to_owned),
        );
    }
    let mut functions = Vec::new();
    let mut errors = Vec::new();
    let mut alias_total = 0;
    let mut version_total = 0;
    for name in &names {
        let mut aliases = Vec::new();
        let mut pages = client
            .list_aliases()
            .function_name(name)
            .into_paginator()
            .send();
        while let Some(page) = pages.next().await {
            aliases.extend(
                page.map_err(|error| service_error("ListAliases", error))?
                    .aliases()
                    .iter()
                    .cloned(),
            );
        }
        let mut repointed = Vec::new();
        let initial_errors = errors.len();
        for alias in aliases {
            if alias.function_version() == Some("$LATEST") && alias.routing_config().is_none() {
                continue;
            }
            let alias_name = alias.name().ok_or("missing Lambda alias name")?;
            if !call.dry_run {
                let revision = alias
                    .revision_id()
                    .ok_or("missing Lambda alias revision ID")?;
                let result = client
                    .update_alias()
                    .function_name(name)
                    .name(alias_name)
                    .function_version("$LATEST")
                    .revision_id(revision)
                    .routing_config(
                        AliasRoutingConfiguration::builder()
                            .set_additional_version_weights(Some(Default::default()))
                            .build(),
                    )
                    .send()
                    .await;
                if let Err(error) = result {
                    errors.push(format!(
                        "update_alias {name}:{alias_name}: {}",
                        error
                            .as_service_error()
                            .and_then(|service_error| service_error.code())
                            .unwrap_or("Unknown")
                    ));
                    continue;
                }
            }
            if call.dry_run {
                anvil_task_contract::log(
                    "DEBUG",
                    format_args!("(dry-run) Would point {name}:{alias_name} at $LATEST"),
                );
            } else {
                anvil_task_contract::log(
                    "DEBUG",
                    format_args!("Pointed {name}:{alias_name} at $LATEST"),
                );
            }
            repointed.push(alias_name.to_owned());
        }
        let mut deleted = Vec::new();
        if errors.len() == initial_errors {
            let mut versions = Vec::new();
            let mut pages = client
                .list_versions_by_function()
                .function_name(name)
                .into_paginator()
                .send();
            while let Some(page) = pages.next().await {
                let page = page.map_err(|error| service_error("ListVersionsByFunction", error))?;
                versions.extend(
                    page.versions()
                        .iter()
                        .filter_map(|function| function.version())
                        .filter(|version| *version != "$LATEST")
                        .map(str::to_owned),
                );
            }
            for version in versions {
                // Only published numeric versions may be removed.
                if version.is_empty() || !version.bytes().all(|byte| byte.is_ascii_digit()) {
                    errors.push(format!("invalid published version {name}:{version}"));
                    continue;
                }
                if !call.dry_run
                    && let Err(error) = client
                        .delete_function()
                        .function_name(name)
                        .qualifier(&version)
                        .send()
                        .await
                {
                    errors.push(format!(
                        "delete_function {name}:{version}: {}",
                        error
                            .as_service_error()
                            .and_then(|service_error| service_error.code())
                            .unwrap_or("Unknown")
                    ));
                    continue;
                }
                if call.dry_run {
                    anvil_task_contract::log(
                        "DEBUG",
                        format_args!("(dry-run) Would delete {name}:{version}"),
                    );
                } else {
                    anvil_task_contract::log("DEBUG", format_args!("Deleted {name}:{version}"));
                }
                deleted.push(version);
            }
        }
        alias_total += repointed.len();
        version_total += deleted.len();
        if !repointed.is_empty() || !deleted.is_empty() {
            functions.push(json!({"function_name":name,"aliases_repointed":repointed,"versions_deleted":deleted}));
        }
    }
    let summary = format!(
        "{version_total} Lambda versions and {alias_total} aliases across {} functions in {}",
        functions.len(),
        call.region
    );
    let action = if call.dry_run {
        format!("(dry-run) Would remove/repoint {summary}")
    } else {
        format!("Removed/repointed {summary}")
    };
    let failure = (!errors.is_empty()).then(|| {
        format!(
            "{} Lambda alias/version operations failed in {}",
            errors.len(),
            call.region
        )
    });
    Ok(finish(
        call,
        json!({"planned":call.dry_run,"functions_matched":names.len(),"functions_changed":functions,"versions_deleted_total":version_total,"aliases_repointed_total":alias_total,"errors":errors}),
        vec![action],
        failure,
    ))
}
