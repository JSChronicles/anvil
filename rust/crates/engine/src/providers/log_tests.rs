//! Exercise the production lifecycle without opening any provider SDK.
use super::{Cloud, Driver, Policy, ScopedTarget};
use anvil_task_contract::ProtocolResult;
use serde_json::{Value, json};

struct Offline;

impl Driver for Offline {
    const MODES: &'static [&'static str] = &["offline"];

    fn configure(
        _: &mut Cloud,
        _: &Value,
        _: Option<&[String]>,
        _: Option<&[String]>,
    ) -> ProtocolResult<Policy> {
        unreachable!("tests supply an already configured target")
    }

    async fn open(plan: &Cloud) -> ProtocolResult<Self> {
        if plan.name == "denied" {
            return Err("private-auth-detail".into());
        }
        Ok(Self)
    }

    async fn targets(&self, plan: &Cloud) -> ProtocolResult<Vec<ScopedTarget>> {
        if plan.name == "unavailable" {
            return Err("private-discovery-detail".into());
        }
        plan.diagnostics().candidates(2);
        Ok(vec![ScopedTarget {
            id: "one".into(),
            name: "one".into(),
            kind: "entity".into(),
            regions: vec!["global".into()],
            metadata: Default::default(),
        }])
    }
}

pub(super) async fn exercise(provider: &str) {
    for name in ["denied", "unavailable", "filtered"] {
        let plan: Cloud = serde_json::from_value(json!({
            "name":name,"provider":{"name":provider,"mode":"offline"}
        }))
        .unwrap();
        assert_eq!(
            plan.resolve_with::<Offline>().await.is_ok(),
            name == "filtered"
        );
    }
}
