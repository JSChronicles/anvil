use super::{Result, Value};

pub(super) const DEFAULT_OUTPUT: &str = "non-org-cloudtrail-report.html";

pub(super) fn run(
    output: &mut std::io::BufWriter<std::fs::File>,
    results: Vec<Value>,
    _summary: &Value,
    metadata: &Value,
    _path: &std::path::Path,
) -> Result<()> {
    super::aws_reports::cloudtrail(output, &results, metadata)?;
    Ok(())
}
