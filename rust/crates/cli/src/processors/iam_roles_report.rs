use super::{Result, Value};
use std::io::Write;
pub(super) const DEFAULT_OUTPUT: &str = "iam-roles.html";

pub(super) fn run(
    output: &mut std::io::BufWriter<std::fs::File>,
    results: Vec<Value>,
    _summary: &Value,
    metadata: &Value,
    path: &std::path::Path,
) -> Result<()> {
    let sidecars = super::audit::render(
        output,
        "iam_roles_report",
        "list_iam_role",
        results,
        metadata,
    )?;
    output.flush()?;
    sidecars.write(path)?;
    Ok(())
}
