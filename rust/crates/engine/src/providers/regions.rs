use anvil_task_contract::ProtocolResult;
use std::collections::{BTreeMap, HashSet};

pub fn is_region_selector(value: &str) -> bool {
    value == "all" || value.contains(['*', '?', '['])
}

pub(crate) fn select_regions(
    provider: &str,
    configured: &[String],
    available: &BTreeMap<String, bool>,
) -> ProtocolResult<Vec<String>> {
    let mut effective = Vec::new();
    let mut seen = HashSet::new();
    for selector in configured {
        let selected: Vec<_> = if selector == "all" {
            available.keys().collect()
        } else if is_region_selector(selector) {
            let matcher = globset::GlobBuilder::new(selector)
                .backslash_escape(false)
                .build()?
                .compile_matcher();
            let matches: Vec<_> = available
                .keys()
                .filter(|region| matcher.is_match(region))
                .collect();
            if matches.is_empty() {
                return Err(format!(
                    "{provider} region selector {selector:?} matched no known regions"
                )
                .into());
            }
            matches
        } else {
            vec![selector]
        };
        for region in selected {
            if seen.insert(region) {
                if available.get(region) == Some(&true) {
                    effective.push(region.clone());
                } else if selector != "all" {
                    anvil_task_contract::log(
                        "WARNING",
                        format_args!(
                            "{provider} region {region:?} is unavailable and will be skipped"
                        ),
                    );
                }
            }
        }
    }
    if effective.is_empty() {
        return Err(format!("no effective {provider} regions remain after validation").into());
    }
    Ok(effective)
}
