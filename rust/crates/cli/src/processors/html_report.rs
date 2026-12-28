use super::{Result, Value};

pub(super) const DEFAULT_OUTPUT: &str = "html-report.html";

pub(super) fn run(
    output: &mut std::io::BufWriter<std::fs::File>,
    results: Vec<Value>,
    summary: &Value,
    metadata: &Value,
    _path: &std::path::Path,
) -> Result<()> {
    super::html::render(output, &results, summary, metadata)?;
    Ok(())
}
