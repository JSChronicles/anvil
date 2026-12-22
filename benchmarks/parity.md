# Python and Rust execution audit

Scope is the public CLI and the native AWS workflow. Evidence comes from the
local fixture suites. Live SDK throttling, retry budgets and log text across
all services are outside these checks.

| Area | Finding | Regression checks or source |
| --- | --- | --- |
| Ordering | Both engines honor dependency order. Concurrent work can finish in a different order. The Rust CLI restores AWS report order when writing artifacts. | `test_artifact_parity.py`, `test_standalone_account_failure_commands_and_report_order` |
| Retries | Failed-result reruns and processor retries have coverage. Task-specific Python retry policies and SDK transport retries need separate comparison. A successful rerun does not establish equivalent backoff. | `test_native_retry`, `test_retry_after_task_edit`, Python AWS tasks and Rust AWS service clients |
| Fail-fast | Errors stop queued work within the configured target. Overlapping calls settle and activated finalizers can run. | `test_aws_fail_fast_records_match_python`, `test_fail_fast_lets_overlapping_calls_settle`, `test_fail_fast_is_scoped_to_one_configured_target` |
| Results | Compare decoded JSONL, field order, status and rendered HTML. Engine labels and volatile timestamps differ. Scoped Rust execution previously used the entire batch interval for each entity, inflating utilization. | `test_artifact_parity.py`, `test_native_html.py`, `workflow/scoped.rs` |
| Logging | Component logs and failed-result command output have coverage. Diagnostic wording and SDK errors are engine-specific. | `test_component_logs`, `test_standalone_account_failure_commands_and_report_order` |
| Defaults | Both default to 10 workers, one parallel region, a limit of eight regions and fail-fast off. | `src/anvil/descriptors.py`, `rust/crates/engine/src/workflow.rs` |

Run from the checkout with the release CLI and engine rebuilt together.
Use `python -m pytest -o addopts='' tests rust/tests`. Do not replace the
executables mid-suite on Windows.
