# Phase 1 — Verify Rust execution parity and close gaps

**Status** Planned. This phase covers Anvil workflow execution, independent of the Workshop WASM upgrade.

Use the existing Rust CLI as the candidate engine. Decide which workflows can move to it safely and which still require the Python runner.

## Starting points

- Python baseline at `d89a63f` on `remove/historical_backfill_scripts` includes `src/anvil/runner.py`, `src/anvil/task_scheduler.py` and `tests/task_redesign/test_task_instance_scheduler.py`.
- Rust candidate at `fa9d008` on `improvement/rust-cli` already includes task graph planning in `rust/crates/engine/src/workflow/dependencies.rs` and a worker pool in `workflow/workers.rs`. Review `improvement/rust` for additional relevant work before porting any gaps.

## Work

- [ ] Trace representative native, Python plugin and mixed workflows from YAML to results. Record which runtime owns dependency resolution, scheduling, worker limits, retries, backoff, rate limits and execution state for each path.
- [ ] Replay identical offline fixtures through both runners. Cover independent tasks, fan-out and joins, failed dependencies, cycles, worker crashes, throttling and cancellation. Compare invocation counts, ordering constraints, skips, errors, exit codes and output artifacts. Normalize timestamps and generated IDs only. Never replay live mutations for comparison.
- [ ] Extend the Rust branch's existing parity tests for discrepancies. Resolve each gap separately using the existing task contract. Preserve Python plugin support. Consider PyO3 and maturin only if measurements justify a new boundary.
- [ ] Benchmark both paths with matching worker limits and fixed mock latencies. Separate startup from steady-state throughput, p95 task wait, CPU and peak memory. Record repeated measurements for small and large graphs, including time spent waiting on simulated providers.
- [ ] Pilot passing workflows with explicit engine selection. Keep Python available for the next run. Never automatically restart a partially executed workflow on another engine.

## Decision

Publish a workflow coverage table, benchmark results and a tested rollback procedure. Recommend a default switch only for workflows with passing compatibility tests, verified concurrency limits, no duplicate side effects and no unexplained performance regressions. Keep unsupported workflows on Python and list the remaining gaps.

The existing worker pool checks workers out through shared references. Keep its mutex for shared mutation. Evaluate `SyncView` only for fields whose access can require an exclusive borrow.
