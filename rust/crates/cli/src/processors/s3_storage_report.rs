use super::{Result, Value};
use std::io::Write;
pub(super) const DEFAULT_OUTPUT: &str = "s3-storage.html";

pub(super) fn run(
    output: &mut std::io::BufWriter<std::fs::File>,
    results: Vec<Value>,
    _summary: &Value,
    metadata: &Value,
    path: &std::path::Path,
) -> Result<()> {
    let sidecars = super::audit::render(
        output,
        "s3_storage_report",
        "list_storage_lens_usage",
        results,
        metadata,
    )?;
    output.flush()?;
    sidecars.write(path)?;
    Ok(())
}
