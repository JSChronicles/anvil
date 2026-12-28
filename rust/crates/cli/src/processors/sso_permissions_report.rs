use super::{Result, Value};
use std::io::Write;
pub(super) const DEFAULT_OUTPUT: &str = "sso-permissions-explorer.html";

pub(super) fn run(
    output: &mut std::io::BufWriter<std::fs::File>,
    results: Vec<Value>,
    _summary: &Value,
    metadata: &Value,
    path: &std::path::Path,
) -> Result<()> {
    let sidecars = super::audit::render(
        output,
        "sso_permissions_report",
        "list_sso_permission_assignment",
        results,
        metadata,
    )?;
    output.flush()?;
    sidecars.write(path)?;
    Ok(())
}
