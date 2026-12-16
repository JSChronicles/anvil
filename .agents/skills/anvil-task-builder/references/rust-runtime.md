# Anvil Rust Runtime

Paths in this reference are relative to the repository root. Python is the
default engine. Use `anvil run --engine rust` to exercise Rust scheduling and
check which backend actually ran the task.

## Native Tasks

- Define handlers in the provider code under `rust/crates/engine/src/`. Built-in
  tasks share the engine crate and workspace lockfile. The shared
  `Invocation` and `TaskResult` types live in
  `rust/crates/task-contract/src/lib.rs`.
- For AWS, follow the routing in `workflow.rs` and the native handler in
  `provider.rs`. For prepared targets, follow the provider-specific handler in
  `datadog.rs` or `gcp.rs`, `native_cloud.rs`, and the dispatch selection in
  `src/anvil/_rust_provider.py`. Keep its stock task identity check so a
  same-named Python extension still gets its own implementation. Confirm how
  task scope and dependency inputs reach the chosen handler.
- Keep the Python stock task's discovery and operator-facing metadata when
  porting an existing task. Use `TaskResult::success`, `failure`, or `skipped`
  as appropriate. Preserve invocation identity, result field names and types,
  error and skip semantics, and audit actions in `TaskResult.actions`.
- Check `Invocation.dry_run` before mutations. Handle bad metadata and expected
  provider errors as task results. Match pagination, filtering, and partial
  success behavior when the Python implementation handles them.

## Providers And Scheduling

Use the [provider lifecycle reference](provider-runtime-lifecycle.md) for
mode, ownership, and filter semantics. Trace the concrete path before changing
discovery, auth, credentials, session reuse, or task routing.

| Path | Where to look |
| --- | --- |
| AWS native workflow | `rust/crates/engine/src/provider.rs` and `workflow.rs` own the Rust workflow's provider and scoped scheduling. `src/anvil/_rust_engine.py` plans the launch and bridges Python tasks. |
| Datadog and GCP prepared workflows | `src/anvil/_rust_cloud.py` connects Python provider policy to native operations. `src/anvil/_rust_provider.py` prepares the plan. Rust handles the provider operations and selected native tasks. |
| Azure prepared workflow | Python provider discovery and SDK sessions feed the Rust scheduler. Python tasks use those sessions. |

Keep credential material out of command arguments, logs, and result artifacts.
Inspect `plan_workflow()` in `src/anvil/_rust_engine.py` for supported provider
combinations and fallback. Keep YAML, summary, JSONL, per-target results, and
post-processing compatible with the Python path.

## Executable Task Plugins

- Use `rust/examples/noop-plugin/` and `rust/examples/mixed-plugin-workflow.yaml`
  as the executable and configuration examples. AWS plugin registration uses
  `anvil-rust-engine register-task-plugin <task-name> <executable>`. Python
  packages use the entry points in the [Python runtime contract](runtime-contract.md).
- Follow the versioned newline-delimited JSON protocol in
  `rust/crates/task-contract/src/lib.rs`. Advertise the protocol version and
  supported names. Return one matching result per invocation in request order,
  then handle the stop request. Reserve stdout for messages and send logs to
  stderr. Use the invocation's context to open any required client in the worker.

## Verification

Build the release workspace first because the CLI integration tests launch
the engine and plugin from its release output:

```text
cargo fmt --all --check --manifest-path rust/Cargo.toml
cargo build --release --locked --manifest-path rust/Cargo.toml --workspace
cargo test --release --locked --manifest-path rust/Cargo.toml --workspace
uv run pytest -o addopts="" rust/tests -q
```

Pick a relevant offline fixture. Use `test_native_cloud.py` for native
Datadog/GCP dispatch, `test_aws_workflow.py` for AWS and executable plugins,
`test_prepared_providers.py` for prepared scheduling, and
`test_artifact_parity.py` for CLI output comparison.

For a port, compare Python and Rust using the same config and fixture. Verify
the intended backend and provider calls, scope and task counts, dry-run and
actions, errors and skips, and the artifact fields affected by the change.
Account for volatile run IDs, timestamps, durations, and engine provenance
when comparing artifacts. Use `uv run anvil validate --tasks` when Python
discovery or the Python counterpart changes.
