use super::{Result, Value};
use std::io::Write;
pub(super) const DEFAULT_OUTPUT: &str = "anvil.sarif";

pub(super) fn run(
    output: &mut std::io::BufWriter<std::fs::File>,
    results: Vec<Value>,
    _summary: &Value,
    metadata: &Value,
    _path: &std::path::Path,
) -> Result<()> {
    let report = super::sarif::render(&results, metadata)?;
    serde_json::to_writer_pretty(&mut *output, &report)?;
    output.write_all(b"\n")?;
    Ok(())
}
