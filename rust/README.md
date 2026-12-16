# Anvil Rust workspace

The workspace uses one Cargo lockfile and one build directory. The default build
produces `anvil-rust-engine`, the executable bundled in native Anvil wheels.

- [Engine](crates/engine) contains the scheduler, providers, and built-in tasks, including `noop`.
- [Task contract](crates/task-contract) defines the protocol shared by the engine and task plugins.
- [Examples](examples) contains sample workflows and a standalone task plugin.
- [Benchmarks](benchmarks) and [integration tests](tests) exercise the Rust and Python engines.

## Local noop benchmark

The local benchmark compares the existing Python scheduler with three task
types on the Rust scheduler. It runs the Rust built-in, the separately built
Rust task executable, and the existing Python `noop` with single-task and
batched requests. All paths use the same local targets, serial regions per target,
and bounded target concurrency. The driver checks every task result against the
existing Python scheduler.

From the repo root on Windows, with the Anvil environment installed:

```powershell
cargo build --release --locked --manifest-path rust/Cargo.toml -p anvil-task-contract --example noop-scheduler
cargo build --release --locked --manifest-path rust/Cargo.toml -p anvil-noop-plugin
.venv/Scripts/python.exe rust/benchmarks/benchmark.py
```

Use `--targets 1 1000 --regions 8 --workers 1 4 --repeats 5` to set the workload
and `--live` to pass `dry_run=false` to the same local fixture. The controller
rotates execution order and reports medians. Set the maximum number of
invocations per request with `--batch-size` (default 32). To try another compatible
task executable, pass its path with `--plugin`. Use `--binary` to select the
Rust scheduler binary.

- **Wall time** includes launch, initialization, dispatch, JSON output, and
  shutdown. External paths start one persistent process per worker and use
  buffered writes to send JSON requests and responses. The batched
  scheduler groups whole targets when they fit and keeps each target's regions
  serial on the same worker when a target needs multiple requests.
- **Startup time** runs from process launch until the runner signals that it is
  ready for work, including Python worker initialization in the mixed path.
- **Execution time** starts after setup and includes scheduling and result
  collection. Tasks per second uses this window.
- **IPC calls** counts worker request-response exchanges. Every invocation still
  produces a separate task result, including invocations in a partial batch.
- **CPU and peak memory** come from a Windows job object containing the
  measured process and its descendants. CPU combines user and kernel time.
  Peak memory is the job's peak committed memory in MiB. Windows CPU
  accounting can round very short runs down to zero.

The Python baseline enters the existing provider scheduler with a fixture
provider. It still builds Anvil's internal result objects and fixture sessions.
The Rust implementation assembles the comparable task records directly. This
benchmarks a slice of runtime overhead. AWS discovery, credential refresh,
SDK clients, task graphs, and the full Anvil CLI are outside this fixture.

## Task contract version 1

The [Rust task contract crate](crates/task-contract/src/lib.rs) defines the request and
result types used by both Rust task implementations. The external executable
and [benchmark Python adapter](benchmarks/runner.py) use the same newline-delimited JSON over
stdin and stdout. Keep stdout for the protocol and write logs to stderr.

1. The worker advertises its supported tasks with
   `{"protocol_version":1,"task_names":["noop"]}`.
2. The scheduler sends `{"type":"run","invocations":[...]}`. Each invocation
   carries task ID and name, provider, target identity, region, dry-run state,
   metadata, and dependency data. The optional `dependency_task_results` list
   identifies inputs containing a complete producer result. The Python
   adapter restores those inputs to Anvil `TaskResult` objects.
3. The worker responds with `{"results":[...]}`, in request order. Every result
   carries the invocation's task and target identity, region, status, payload,
   recorded actions, error, and skip reason. The scheduler checks the version,
   advertised task, result count, and identity.
4. The scheduler sends `{"type":"stop"}` when finished. The worker exits.

The Python adapter turns those fields into the existing keyword arguments for
`noop.run()` and creates a fixture session. The executable example is a separate
Cargo package with a dependency on the contract crate. The local benchmark
selects one task implementation per run. The AWS workflow dispatches each task
separately. The worker protocol carries task context and results. It supplies
no live SDK session across processes.

## Azure, Datadog, and GCP workflows

Python is the default engine. Use `--engine rust` to select Rust. The native
PyPI wheels bundle the engine for Windows x64, Linux x64 and ARM64, and macOS
Intel and Apple Silicon. Anvil checks the bundled engine before looking in the
checkout or on `PATH`. `ANVIL_RUST_ENGINE` takes precedence.

For a source checkout, build the same Rust workflow executable used by AWS.
Run an existing Azure config with the provider's usual Python extra and
credentials installed:

```powershell
cargo build --release --locked --manifest-path rust/Cargo.toml
uv run --extra azure anvil run --config-file examples/05-azure-simple-subscription.yaml --engine rust --dry-run
```

The Rust scheduler builds the task graph, enforces dependency and concurrency
limits, and handles task eligibility and fail-fast. The CLI writes the standard
result files and uses Rust when rerunning failures from these runs.

- Azure uses its existing Python provider and SDK sessions.
- Datadog uses Rust for its key-pair probe and stock user, monitor, dashboard,
  and disable-user tasks. Existing organization targets, named profiles, site
  selection, and credential environment variables still apply. Rust uses the
  published Datadog HTTP API and honors the existing dry-run behavior.
- GCP uses Google's Rust authentication library for Application Default
  Credentials or the target's `credentials_path`. Project and region discovery
  and `get_project_info` use the Google APIs from Rust. Existing project filters,
  region selectors, and `quota_project_id` still apply.

The Datadog and GCP stock Rust tasks do not require their Python SDK extras.
Installed Python tasks continue to receive the corresponding SDK session and
require the extra as before.

One config can include AWS, Azure, and Cloudflare targets. With `--engine rust`,
AWS uses the native AWS runner, Azure, Datadog, and GCP use the Rust scheduler
for prepared targets, and Cloudflare and other providers use the Python engine.
Mixed workflows share the configured `max_parallel_targets` limit and one
results directory. The summary identifies the engine for each configured target.
JSONL records carry their target's engine so reruns can reuse it. Native AWS
organization targets in mixed workflows run one at a time because their Rust
processes have independent organization locks.

The [mixed-provider dry-run example](examples/mixed-providers-dry-run.yaml)
shows where to put each provider's target IDs. Replace the sample IDs and AWS
profile, then keep the Azure or Cloudflare targets you want to test. Run it
with `--engine rust --dry-run` and the provider credentials and extras for your
selected targets.

Both engines write `summary.json`, `results.jsonl`, and per-target JSON under
`results/<config-stem>/<run-id>/`. Configured post-processors can add reports to
the same directory. Reruns create a fresh run directory and preserve dry-run
from the selected failure records. Rust identifies its runs with an `engine`
field in the summary and JSONL.

The offline tests cover CLI dispatch, artifact parity, and native HTTP operations.
Build the workspace first so the integration tests can launch the engine and plugin:

```powershell
cargo build --release --locked --manifest-path rust/Cargo.toml --workspace
.venv/Scripts/python.exe -m pytest -o addopts='' rust/tests -q
cargo test --release --locked --manifest-path rust/Cargo.toml --workspace
```

## Mixed AWS workflow

From the repository root, build the engine and plugin and run the offline AWS tests:

```powershell
cargo build --release --locked --manifest-path rust/Cargo.toml --workspace
.venv/Scripts/python.exe -m pytest -o addopts='' rust/tests/test_aws_workflow.py -q
```

The tests use local AWS responses with a temporary profile and exercise the
actual AWS SDK clients and Python task worker. They need no AWS sign-in.

After signing in to the `chronicles` profile, run the eight-region example:

```powershell
$anvilAccount = aws sts get-caller-identity --profile chronicles --query Account --output text
uv run anvil run --config-file rust/examples/mixed-workflow.yaml --engine rust --include $anvilAccount
```

Anvil finds the release binary in this checkout or on `PATH`. Set
`ANVIL_RUST_ENGINE` to use a different binary. The launcher supplies its own
Python interpreter to the worker. The example explicitly limits the live run
to the profile's own account. To let the engine discover active organization
accounts, omit both `--include` and the config's account filters.

The Rust runner supports configured AWS targets with the following modes.

- `organization` discovers active accounts and applies `include` or `exclude`
  from YAML or the CLI. Selectors accept 12-digit IDs and the `management` and
  `payer` aliases. The profile's own account uses its base credentials. For
  other accounts, the engine assumes `role_name`, which defaults to
  `OrganizationAccountAccessRole`.
- `accounts` uses the YAML `include` list directly. The CLI `--include` narrows
  it. Without `role_name`, use one account matching the caller identity.
  With `role_name`, the engine assumes that role in each selected account.
- Both modes accept `profile`, `role_name`, `role_session_name`, and
  `external_id` in provider options. Organization mode accepts explicit
  regions, `all`, and glob selectors. Accounts mode takes explicit regions.
  The default region is `us-east-1`.

Use the same concurrency fields as Python Anvil. Set
`max_parallel_targets` at the top level and the other limits under each target:

```yaml
max_parallel_targets: 2
targets:
  - name: inventory
    max_workers: 2
    max_parallel_regions: 3
    # Add the AWS provider and tasks as in mixed-workflow.yaml.
```

`max_parallel_targets` defaults to 1. Targets for the same AWS organization
share account and region discovery for the run and execute one at a time.
`max_workers` limits active accounts per target and defaults to 10.
`max_parallel_regions` limits active regions within each account, accepts 1–4,
and defaults to 1.
Tasks within one region obey their dependency order. Results keep account and
region order even when requests finish out of order. Each region owns its SDK
session and creates an EC2 client only when needed. Python and executable task
workers start on demand and are reused. More active regions can increase the
number of workers, up to the number of concurrently executing region slots
per executable.

The Rust executable returns target-result JSON with task timing, payloads,
and actions. The `anvil run` launcher writes that result into the usual run
directory with a summary and JSONL for `anvil results`. An individual task
failure is recorded alongside the other results and sets a nonzero exit code.
The CLI discovers installed Python tasks and their execution scopes from Anvil's
task catalog. Rust runs regional tasks per account and region, account-scoped
tasks once per account, and configured-target tasks once in the first effective
region. For an organization, configured-target tasks use the management account
even when account filters exclude it from regional and account-scoped work.
In accounts mode, configured-target tasks require one selected account.
Python task workers use Boto3 with the profile and role selected by Rust and
close their AWS clients after each invocation. Trusted external task
executables receive the same AWS session settings in the task contract, including
the bootstrap region and AWS partition. They use their own SDK clients and
resolve credentials locally. The run summary includes the result of the Rust
SDK authentication check, and configured post-processors run on the usual
result artifacts.

`--progress bar` displays Rust workflow progress in the standard Anvil renderer.
`anvil results --rerun` uses the engine recorded in the original run
and narrows execution to the failed accounts, regions, and tasks plus their
dependencies. Rust reruns preserve dry-run mode from the original results.

Use `depends_on` with task invocation IDs. An ordinary task is skipped when
any dependency fails or is skipped. A task marked `always_run` can still run
after its dependencies settle. Use `dependency_data` to pass a producer result,
a dotted field such as `result.vpc_count`, or the producer's status, error, or
actions. When a broader task depends on several narrower invocations, it waits
for their results and receives the selected values as a list in account and
region order. The eight-region workflow passes the Rust VPC count to Python
through this mechanism. Invalid task references and cycles fail before AWS
discovery.

Set `fail_fast: true` on a target to stop new ordinary work when execution fails.
In-flight work settles normally. For entity-queued workflows, result artifacts
omit accounts that never left the queue. Queued tasks in admitted accounts
report `skip_reason: fail_fast`. A workflow with configured-target tasks or
regional fan-in records skipped task instances across the graph. An
`always_run` finalizer still runs if its dependency chain started, including
through a skipped intermediate task. Other configured targets continue independently.

To run all three task backends, register the independently built example
executable once under its task name:

```powershell
.\rust\target\release\anvil-rust-engine.exe register-task-plugin report_vpc_count rust/target/release/anvil-noop-plugin.exe
```

Then run the ordinary YAML workflow:

```powershell
uv run anvil run --config-file rust/examples/mixed-plugin-workflow.yaml --engine rust --include $anvilAccount
```

The built-in Rust `count_vpc` passes its count to the executable's
`report_vpc_count` task. The existing Python `noop` then receives the reported
count. The registration lives in `%APPDATA%\anvil\task-plugins` on Windows
or `$XDG_CONFIG_HOME/anvil/task-plugins` on other platforms, defaulting to
`~/.config/anvil/task-plugins` when `XDG_CONFIG_HOME` is unset.
`ANVIL_TASK_PLUGIN_DIR` overrides the directory. Each workflow resolves
registered tasks by YAML `name`. An optional `--task-executable TASK_ID=PATH`
override takes precedence for that invocation. Standard tasks retain their
built-in backend assignments.

The runner starts each selected executable on demand, checks its advertised
protocol version and task names, and reuses it across regions. Executables run
with the caller's normal process permissions and receive task context and
dependency data over the worker protocol.

To compare the same workflow in Python Anvil and the mixed Rust/Python runner
after signing in, use the same account and YAML:

```powershell
.venv/Scripts/python.exe rust/benchmarks/benchmark_mixed.py rust/examples/mixed-workflow.yaml --include $anvilAccount
```

The benchmark runs both read-only tasks in each region. It verifies matching
task results and actions, then saves one sample per implementation with wall
time, CPU time, and peak committed memory for the whole process tree. The
Python baseline writes the normal run artifacts. The comparison JSON is
saved in that run directory.

## Live AWS comparison

The separate AWS binary loads the named profile using the official Rust SDK.
It describes the organization, checks the profile's account, paginates active
account and region discovery, validates direct account access, and runs one
dry-run noop per selected region. Its session is a regional SDK configuration.
The noop itself needs no regional service client or network call.

```powershell
cargo build --release --manifest-path rust/Cargo.toml
.venv/Scripts/python.exe rust/benchmarks/benchmark_aws.py path/to/python-run/memory.json
```

The controller takes the exact account and ordered regions from the successful
Python run, checks task-result parity, and writes `rust-memory.json` beside the
Python measurement. Both use Windows job peak committed memory. The Rust binary
covers only this AWS execution path. Its SDK configuration shares credential and
HTTP infrastructure across regional scopes, and it omits the general Anvil CLI
and its result-file writes, so the comparison includes those design differences.

To compare `count_vpc` on the same account and ordered regions, pass the
measured Python `noop` run as the scope:

```powershell
.venv/Scripts/python.exe rust/benchmarks/benchmark_aws.py path/to/python-noop/memory.json --count-vpc
```

This measures Anvil's existing Python `count_vpc` through its CLI, then the
native task using the Rust EC2 SDK paginator. Each SDK makes read-only
`DescribeVpcs` calls with the same regional configuration. The controller
compares task results and actions, allowing for API response order in VPC IDs,
and saves both measurements beside the new Python run's results.
