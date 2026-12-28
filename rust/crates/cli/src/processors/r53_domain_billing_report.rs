use super::{Result, Value};
use std::io::Write;
pub(super) const DEFAULT_OUTPUT: &str = "r53-domain-billing.html";

pub(super) fn run(
    output: &mut std::io::BufWriter<std::fs::File>,
    results: Vec<Value>,
    _summary: &Value,
    metadata: &Value,
    path: &std::path::Path,
) -> Result<()> {
    let sidecars = super::audit::render(
        output,
        "r53_domain_billing_report",
        "list_route53_domain",
        results,
        metadata,
    )?;
    output.flush()?;
    sidecars.write(path)?;
    Ok(())
}
