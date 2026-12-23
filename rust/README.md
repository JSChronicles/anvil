# Anvil Rust workspace

The workspace uses one Cargo lockfile and one build directory. The default build
produces `anvil` and `anvil-rust-engine`. Keep both executables together.

## Standalone CLI

For releases with standalone archives and `SHA256SUMS`, download the installer
from the matching GitHub release or use the copy in this checkout. Run
`sh scripts/install-anvil.sh` on Linux or macOS, or
`./scripts/install-anvil.ps1` in PowerShell on Windows x64.
The installer verifies the archive and installs both executables in
`$HOME/.local/anvil/bin`. Add that directory to PATH. Run the same command
again to upgrade, or pin a tag with a positional argument on Unix or
`-Version` on Windows. For offline installs, place the archive and checksums
together and set `ANVIL_RELEASE_DIR` on Unix or pass `-ReleaseDir` on Windows.

Before a release is available, extract the platform archive from the wheels
workflow or build from the repository root
with `cargo build --release --locked --manifest-path rust/Cargo.toml`.
The standalone executable plans each config in Rust. Native workflows run
without an interpreter, even if `ANVIL_PYTHON` is configured. Task lists default
to `noop`. Both `noop` and the intentional failure task `noop_fail` work on
any native provider. Folder components use the existing directory layout.

| Provider | Native modes | Built-in tasks |
| --- | --- | --- |
| AWS | `organization`, `accounts` | [AWS inventories, reports, and cleanup](#native-aws-tasks) |
| Cloudflare | `accounts`, `zones` | `list_zone`, `list_account_member`, `list_dns_record`, `remove_account_member`, `list_account_waf_ruleset`, `list_zone_waf_ruleset` |
| GitHub via Octocrab | `organizations`, `repositories` | `list_member`, `list_team`, `list_team_member`, `audit_branch_protection`, `audit_repo_security_settings`, `audit_rulesets`, `list_code_scanning_alert`, `list_dependabot_alert`, `list_secret_scanning_alert`, `remove_member`, `remove_team`, `remove_team_member`, `search_code` |
| GitLab | `groups`, `projects` | `list_member`, `remove_member`, `audit_branch_protection`, `audit_repo_security_settings`, `audit_rulesets`, `list_code_scanning_alert`, `list_dependabot_alert`, `list_secret_scanning_alert`, `search_code` |
| GCP | `projects` | `get_project_info` |
| Datadog | `organization` | `list_user`, `list_monitor`, `list_dashboard`, `disable_user` |
| Azure public cloud | `subscriptions`, `tenant` | `count_resource_groups` |

GitHub uses Octocrab for token-backed native targets. Set `GITHUB_TOKEN` or
`GH_TOKEN`, or select an environment variable with `provider.options.token_env`.
Named and default GitHub profiles, `api_version` and HTTPS Enterprise `api_url`
prefixes work with the same YAML. Only use trusted endpoints and profiles.
`validate --auth` checks local settings without calling GitHub.

Use `repositories` with explicit `owner/repo` values, or `organizations` with
owner logins. Give organization membership tasks their own target. Repository
audits in organizations mode discover visible repositories. Both modes require
`include` and allow narrowing with `--include`. Neither accepts `exclude`.
See the [multi-target example](../examples/14-github-multi-target.yaml).
Configure `search_code` in its own target. Membership removal honors `--dry-run`.
GitHub App, netrc and GitHub CLI credentials and Python plugins use the existing
Python adapter for the selected target.
Install `anvil[github]` in that environment. Native member listings project
the identity fields returned by the list API without extra per-user lookups.

GitLab uses `provider.options.token_env` and supports `auth_type: private` or
`oauth`, custom instance URLs, CA certificates, and named or default profiles.
Both modes accept numeric IDs or full paths in `include` and `exclude`.
Only projects support security audits and code search. Member removal applies
to direct memberships and honors `--dry-run`. The vulnerability tasks use the
GitLab project vulnerability REST API, which requires security dashboard access
and is being deprecated by GitLab.
Native GitLab reads retry transient failures up to four times, honoring
`Retry-After` within the retry budget. Each paginated collection is limited to
10,000 pages or ten minutes and fails explicitly if the limit is exceeded.
Member deletions use a single HTTP attempt per selector.
See the [GitLab examples](../examples/25-gitlab-simple-project.yaml).

Cloudflare uses `CLOUDFLARE_API_TOKEN` or the paired `CLOUDFLARE_API_KEY` and
`CLOUDFLARE_EMAIL`. Existing profiles and environment variable overrides work
with either credential type. Use trusted configurations only. A custom
`base_url` receives credentials. Explicit IDs skip discovery. Test removals
with `--dry-run` and review the planned member IDs before running live.

AWS uses its SDK credential chain. GCP supports ADC, `credentials_path` and
`quota_project_id`. Datadog uses `DD_API_KEY`, `DD_APP_KEY` and `DD_SITE` or
the existing explicit site and credential variable names. Azure supports
service principals through `AZURE_TENANT_ID`, `AZURE_CLIENT_ID` and
`AZURE_CLIENT_SECRET` or the equivalent provider options. Prefer environment
variables for secrets. Without a client secret, Azure uses federated workload identity when configured,
then managed identity or developer credentials from Azure CLI or Azure Developer
CLI. Explicit workload and managed identities fail closed if authentication
fails. Developer credentials require the corresponding tool on PATH.

### Native AWS tasks

The standalone CLI runs these stock tasks with the Rust SDK. All corresponding
Python tasks remain available. To run a workflow through Python, install Anvil
and its AWS dependencies in the selected Python environment and use
`anvil run --config-file workflow.yaml --engine python`. Use a fresh run to
compare implementations. Check `task_engine` in the task records.

| Scope | Inventory and reporting | Changes resources unless dry-run is enabled |
| --- | --- | --- |
| Region | `count_vpc`, `count_subnets_with_timings`, `compare_asg_to_cluster_instances`, `list_lambdas_by_runtime`, `detect_deprecated_lambda_runtimes`, `list_non_org_cloudtrail`, `inactive_account_resource_signal`, `list_waf_regional_resource` | `remove_non_org_cloudtrail`, `remove_default_vpc`, `remove_lambda_version` |
| Account | `get_aws_inline_policies`, `list_iam_role`, `list_iam_user`, `list_route53_domain`, `list_waf_cloudfront_resource` | `remove_cloudformation_stack`, `remove_iam_role`, `remove_iam_user`, `set_iam_account_alias`, `disable_old_access_key` |
| Configured target | `get_aws_sso_inline_policies`, `get_organization_structure`, `inactive_account_context`, `inactive_account_cost_signal`, `inactive_account_cloudtrail_signal`, `inactive_account_report`, `list_sso_permission_assignment`, `list_storage_lens_usage` | `remove_idc_user`, `remove_missing_group_assignments`, `remove_unused_assigned_permission_set` |

Use `--dry-run` to inspect the selected resources and actions before running
cleanup. Account tasks use the first resolved region, including CloudFormation.
The Identity Center cleanup tasks require the active instance's owner account.
CloudTrail linked-resource cleanup is opt-in. The Rust task keeps trails when
it cannot inventory enabled regions, treats references in other home regions
as blockers, and skips roles with additional trust principals. Review linked
S3 bucket ownership and sharing warnings carefully. Emptying a bucket includes
its object versions and delete markers.

### Native AWS reporting

`get_aws_inline_policies` reads IAM inline policies once per account, even
when multiple regions are selected. Set `metadata.types` to a nonempty subset
of `[user, role, group]` or omit it to collect all three. This task reads
policy documents even in dry-run mode. Treat the result files as sensitive.
Partial collection errors fail the task and preserve the policies collected.

Two additional inventories run once per configured target. Their results
appear in the target's top-level `tasks` array. In `accounts` mode select a
single explicit account.

- `get_aws_sso_inline_policies` reads IAM Identity Center permission-set
  policies. Set `metadata.identity_center_region` to override the first
  resolved region. Treat the collected documents as sensitive. Failed reads
  preserve the other policies and return collection errors.
- `get_organization_structure` reads the management account's organizational
  units, member accounts, attached service control policies and enabled
  Control Tower controls. A non-management account returns `{"skipped": true}`.
  Unregistered OUs have an empty list of enabled controls.

The [inactive-account example](../examples/38-aws-inactive-account-report.yaml)
runs with the standalone distribution. Set the AWS profile, Athena database,
table and S3 output location for your environment. The context, cost,
CloudTrail activity and final assessment tasks run once per configured target.
`inactive_account_resource_signal` runs per selected account and region.
The final task combines those regional inventories. Incomplete inventory or
unavailable telemetry produces warnings and neutral scores. Inspect the warnings
before acting on the report.

Use `inactive_account_html_report` in the example's `post_run` section for the
specialized viewer. To inventory non-organization trails, use the regional
`list_non_org_cloudtrail` task with `non_org_cloudtrail_html_report`. Set task
metadata `include_cost: false` to skip Cost Explorer. These tasks collect data
even in dry-run mode. Athena queries and AWS API requests may incur charges.
The Python task modules remain available with `--engine python`.

Datadog resolves `provider.options.profile` using the same sources as Python,
in order of precedence. Set `ANVIL_CONFIG` to select a file explicitly. Otherwise
Anvil checks `[tool.anvil.providers]` in the working directory's `pyproject.toml`,
then `anvil.toml`, `.anvil/anvil.toml` and finally `~/.anvil/anvil.toml`. Profiles
live under `[providers.datadog.NAME]` in standalone TOML files. When both the
profile name and inline settings are absent, Anvil uses the `default` profile
if available. A named profile cannot be combined with inline `site`,
`api_key_env` or `app_key_env`. Store credential variable names in profiles.

Save this example as `inventory.yaml` and replace the profile and account ID.

```yaml
schema_version: 2
targets:
  - name: inventory
    provider:
      name: aws
      mode: organization
      options: {profile: example}
    include: ["123456789012"]
    regions: [us-east-1]
    dry_run: true
    tasks: [{name: count_vpc}]
```

```powershell
rust/target/release/anvil validate --config-file inventory.yaml
rust/target/release/anvil run --config-file inventory.yaml
rust/target/release/anvil results --target inventory --type task --json
rust/target/release/anvil results --rerun --results-file results/inventory/<run-id>/results.jsonl
```

Standalone config validation checks YAML, schema v2, target and task names,
component availability, dependency graphs, provider settings and filters.
Use `validate --config-file inventory.yaml --auth` for authentication checks
without task execution. GCP defers authentication to runtime. Custom providers
own validation of their provider-specific options. Each run writes
`summary.json`, `targets/*.json`, and `results.jsonl`. Without `--results-file`,
queries and reruns search the entire local `results` directory, including older runs.
Standalone reruns need the original config and identifiable failure scope.
Older Python records can use `config_file` and an unambiguous task name.
Missing dry-run flags default to dry-run. Select a single run when failure
engines conflict. Reruns skip configured post-run processors.
Add `--benchmark` to a run or rerun for engine elapsed time, per-target
serialization and write durations, and byte counts in `summary.json`.
Use `ANVIL_RUST_ENGINE` to override the sibling engine path.

### Preparing Python providers

For mixed workflows, install Anvil in the selected Python interpreter and put
`uv` on PATH for automatic installation. See [provider dependency modes](../README.md#python-provider-dependencies).

```console
rust/target/release/anvil run --config-file rust/examples/mixed-workflow.yaml --dependencies auto --progress bar --benchmark
```

Anvil prepares the batch before workers start. The terminal shows validation,
then preparation, resolution, download and installation stages as reported by uv.
Use `--progress off` to hide status updates. Anvil reuses matching cached packages
without invoking uv. Native-only plans bypass the installer and Python helper.
Each benchmark summary records the shared batch time in
`dependency_preparation_seconds`. Count it once across a batch.

### Native terminal progress

Standalone `run` and `results --rerun` display a live table on stderr with one
row per configured target. The counter tracks completed execution targets,
such as AWS accounts. The display keeps the YAML order and the existing Rich
colors, dot spinners, 12-cell bars and elapsed times. Long names are truncated
to fit. Narrow terminals prioritize the target and progress columns.

The default `--progress auto` enables the table on interactive terminals outside
CI. Use `--progress bar` to force it or `--progress off` for plain logs.
`NO_COLOR` disables styling. Explicit Python engine runs retain Rich.

### Logging from components

Rust tasks, providers and processors can log from their existing source files.
The helper captures the caller's filename and line number.

```rust
anvil_task_contract::log("INFO", format_args!("Resolved account {account_id}"));
anvil_task_contract::log("WARNING", "Retrying https://example.org/status");
```

Python tasks can continue to use standard `logging` calls, including
`logger.exception(...)`. The Python bridge routes worker records to its
configured logging handler. Standalone Anvil renders the same records in Rust.
The default threshold is `INFO`. Use `--log-level DEBUG` to see all five levels.
The live display highlights paths, URLs, IP addresses, account IDs and numbers.
Plain mode still filters records and shows source locations.

When `ANVIL_LOG_EVENTS=1`, an executable worker can emit a single UTF-8
line on stderr per diagnostic. Only `level` and `message` are required.
Encode multiline exception text with JSON escapes. Keep stdout for results.

```text
anvil-log {"level":"ERROR","message":"Lookup failed","file":"inventory.py","line":42,"exception":"ValueError: missing region"}
```

The native renderer also recognizes lines starting with a standard level
such as `WARNING: retrying`. Unclassified stderr passes through unchanged.
Anvil does not synthesize stack frames when a worker reports only a message.

## Add a Rust task without rebuilding Anvil

In a checkout, build the CLI and engine once. The resulting CLI automatically
scans this checkout's `src/anvil` every time it starts. Put a Rust task beside
the Python tasks in `src/anvil/providers/aws/tasks/show_region.rs`.

```rust
use anvil_task_contract::{Invocation, TaskResult};
use serde_json::json;

pub fn run(call: &Invocation) -> TaskResult {
    TaskResult::success(call, json!({"region": call.region}))
}
```

Add `- name: show_region` to the target's YAML task list. A task can have a
separate invocation `id`. Its filename determines its component name and
the parent provider folder determines where it is available.

```powershell
rust/target/release/anvil list --tasks
rust/target/release/anvil validate --tasks show_region
rust/target/release/anvil run --config-file inventory.yaml
```

Listing scans filenames only. Validation and execution call Cargo for the
selected sources. Cargo reuses incremental builds and checks included files
and dependencies. Anvil caches executables by content under
`~/.cache/anvil/components`. Use `ANVIL_COMPONENT_CACHE` to choose another
writable path. A compiler error stops the run. No per-task registration or
Cargo file is needed. The generated crate provides `anvil_task_contract`,
`serde` and `serde_json`. For extra crates, a single optional `Cargo.toml`
in the component root can supply a shared `[dependencies]` table with registry
versions. Cargo may download crates on the first build.

### Folder conventions

| Path under the component root | Purpose |
| --- | --- |
| `providers/<provider>/tasks/<name>.rs` | Regional task for one provider |
| `providers/tasks/<name>.rs` | Regional task available across providers |
| `providers/<provider>/provider.rs` | Stateless provider adapter |
| `processors/<name>.rs` | Report processor |

Keep helper files private by starting their names with `_`. Give each
component a unique name in its scope. A Python SDK session stays in Python.
Rust AWS workers receive session settings in `call.aws_session` and can use
their own SDK. Check `call.dry_run` before any mutation. Workers must reserve
stdout for the protocol and send diagnostics to stderr.

Provider modules expose
`pub fn run(request: &serde_json::Value) -> anvil_task_contract::ProtocolResult<serde_json::Value>`.
Each invocation is a separate process. A provider receives the configured
`target` and an `operation` of `auth` or `resolve`. Check the provider mode and
return `{"status":"success"}` for successful authentication. For resolution,
return `{"targets":[{"id":"device-1"}]}`. IDs must be unique. Optional entity
fields are `name`, `type`, `regions` and `metadata`. Configure explicit regions
for compatibility with both runtimes. Anvil applies include and exclude filters.

### Write a Rust processor

Save this example as `processors/render_device.rs` under the component root.
Anvil infers the input type from `run`. Existing processors that accept
`&serde_json::Value` continue to work.

```rust
use anvil_task_contract::{ProcessorRunContext, ProtocolResult};
use serde_json::{Value, json};

pub fn run(context: &ProcessorRunContext) -> ProtocolResult<Value> {
    Ok(json!({
        "state": context.summary.get("state"),
        "selected_target": context.target_name,
        "target_file": context.target_result_path(),
        "targets_in_report": context.target_results.len(),
    }))
}
```

Use `post_run: [{processor: render_device, output: summary.json}]` on a target.
The processor receives that target's results and `target_metadata`. Use
`target_result()` for its JSON object and `target_result_path()` for the
actual filename. Set `run_on_failure: true` to include failed targets.

For a whole-run report, use
`anvil results --results-dir RUN_DIR --processor render_device --output summary.json`.
Here `target_results` includes every target. Both selection helpers and
`target_name` return `None` even if the run contains only one target.

Both modes provide `run_dir`, `summary_path`, `summary`, and the run's
`target_result_paths` keyed by target name. Processor settings are in
`metadata`. Return the report as text or JSON. Anvil writes it to the
resolved `output` under `reports/` or prints it when no output is specified.

See [the offline integration examples](tests/test_folder_components.py) for
complete provider, task, processor and YAML examples.

### Deploy compiled components

Use `ANVIL_DEV_ROOT` to explicitly trust a different source root containing
`providers/` and `processors/`. Installed builds require this opt-in to compile
sources. Workflow paths and the current working directory never grant trust.
Only use trusted code, dependencies and executables. They run with your permissions.

```powershell
rust/target/release/anvil build-components --output dist/components
```

This exports the discovered components to a new directory in the same layout.
On the destination machine set `ANVIL_COMPONENT_ROOT` to that directory and
leave `ANVIL_DEV_ROOT` unset. The production root accepts executables only,
using `.exe` on Windows and executable files without extensions on Unix.
Build for the destination OS and architecture. Deployment requires the CLI
and engine alongside each other and needs no Cargo installation.

## Python compatibility

For Python extensions, install Anvil and plugins in a trusted environment.
Set `ANVIL_PYTHON` to select a specific interpreter. Otherwise the CLI checks
the active virtual environment, the closest project `.venv` up to the repository
root, the installed CLI environment and then Python on PATH. Only run discovery
in trusted checkouts, since it can start the project interpreter.
Rust merges installed Python entry points with native and folder components for
listing and validation. Add Python tasks as usual without rebuilding the CLI.
Rust plans each target and resolves Python task scopes before execution.
AWS workers load the selected Python tasks. Other Python-backed targets
use an isolated provider adapter and the Rust task scheduler. `--engine python` forces Python dispatch. `--engine rust`
allows the Rust scheduler to use Python adapters. Once execution starts,
errors do not trigger a second attempt on a different engine.
When only a processor needs Python, Rust checks its entry point before
execution and invokes it against the completed artifacts. Native processors
and Python processors share YAML ordering and `run_on_failure` behavior.
The standalone CLI supports all ten built-in processors in YAML `post_run` and
against saved results. For example, `anvil results --results-dir PATH --processor
html_report` writes a self-contained viewer under `reports/`.

| Processor | Required results | Default file |
| --- | --- | --- |
| `html_report` | Any run | `html-report.html` |
| `sarif_report` | Any run | `anvil.sarif` |
| `inactive_account_html_report` | Target task with record type `inactive_account_report` | `inactive-account-status-report.html` |
| `non_org_cloudtrail_html_report` | Entity task named `list_non_org_cloudtrail` | `non-org-cloudtrail-report.html` |
| `iam_roles_report` | `list_iam_role` | `iam-roles.html` |
| `iam_users_report` | `list_iam_user` | `iam-users.html` |
| `r53_domain_billing_report` | `list_route53_domain` | `r53-domain-billing.html` |
| `s3_storage_report` | `list_storage_lens_usage` | `s3-storage.html` |
| `sso_permissions_report` | `list_sso_permission_assignment` | `sso-permissions-explorer.html` |
| `waf_dashboard` | [Azure WAF inventory](../docs/azure-waf.md), `list_waf_regional_resource` or `list_waf_cloudfront_resource` | `waf-dashboard.html` |

The IAM, Route 53, S3 and SSO reports also write a JSON file beside the HTML.
Set `metadata.old_key_days` on the IAM users processor (default 75) or
`metadata.expiring_days` on Route 53 billing (default 90) to change warning thresholds.
The WAF dashboard writes `findings.json` and `findings.csv`. To join AWS, Azure and
Cloudflare results across targets, run
`anvil results --results-dir PATH --processor waf_dashboard` after all targets finish.
Each `post_run` processor sees only its own target.

Rust embeds the same HTML templates used by Python. Rendering saved results
requires neither Python nor an AWS SDK. Collecting the data may still require
a Python task or provider.

When failures for one target come from both engines, select one run with
`--results-file` to avoid ambiguous retries.

Native wheels and the container install the Rust executable as `anvil` alongside
`anvil-rust-engine`. The portable wheel keeps the Python entry point.

- [CLI](crates/cli) is the front end for the installed `anvil` command. It
  parses arguments, displays help and usage errors, and selects a command
  handler. Native plans parse YAML and check the embedded schema in Rust.
  Python-backed workflows retain Python's configuration and plugin loaders.
  The front end also groups the task listing and selects named tasks for
  `list --detail` and `validate --tasks` from the existing Python task catalog.
  Read-only `results` queries scan and filter JSONL and render tables, JSON, and
  JSONL in Rust. For `results --rerun`, Rust selects failures and plans the
  narrowed entity, region, and task scopes, including dependencies. Retries use the
  same adapters as regular runs, with only the selected scopes and dependencies.
  Portable wheels use the Python CLI directly.
- [Engine](crates/engine) contains the scheduler, providers, and built-in tasks, including `noop`.
- [Task contract](crates/task-contract) defines the protocol shared by the engine and task plugins.
- [Examples](examples) contains sample workflows and a standalone task plugin.
- [Benchmarks](benchmarks) and [integration tests](tests) exercise the Rust and Python engines.

## Built-in provider layout

Each native provider owns a directory under `crates/engine/src/providers/<provider>/`.
Start in its `mod.rs` for the client, discovery and task dispatch. Keep related
handlers in that directory, following the AWS inventory and cleanup modules.
The parent `providers/mod.rs` coordinates cloud plans and defines resolved
targets. Shared region selection lives in `providers/regions.rs`.
Scheduling, dependency ordering and worker management live in `workflow.rs`
and `workflow/`.

Register built-in AWS tasks by scope in `crates/task-contract/src/lib.rs`.
For other native providers, update the `CLOUD` catalog in
`crates/cli/src/extensions.rs` and check mode validation and dispatch.
For independently compiled extensions, follow the [folder conventions](#folder-conventions).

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

The Python CLI without the Rust frontend defaults to Python. The native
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

- Azure can use its existing Python provider and SDK sessions through the bridge.
- Datadog uses Rust for its key-pair probe and stock user, monitor, dashboard,
  and disable-user tasks. Existing organization targets, named profiles, site
  selection, and credential environment variables still apply. Rust uses the
  published Datadog HTTP API and honors the existing dry-run behavior.
- GCP uses Google's Rust authentication library for Application Default
  Credentials or the target's `credentials_path`. Project and region discovery
  and `get_project_info` use the Google APIs from Rust. Existing project filters,
  region selectors, and `quota_project_id` still apply.

Native tasks for AWS, Azure, Cloudflare, Datadog, GitHub and GCP run without Python SDK extras.
Installed Python tasks continue to receive the corresponding SDK session and
require the extra as before.

One config can include AWS, Azure, and Cloudflare targets. The Rust CLI owns
scheduling, reporting and retries even when Python supplies a provider SDK.
Targets share the configured `max_parallel_targets` limit and one results
directory. In a mixed-provider run, different providers can run concurrently.
Targets for the same provider run in sequence because their processes cannot
share resource locks. AWS-only runs retain the engine's organization locks and
normal parallelism. The engine recorded in the artifacts identifies the
scheduler. Individual tasks can still use a Python SDK.

The [mixed-provider dry-run example](examples/mixed-providers-dry-run.yaml)
shows where to put each provider's target IDs. Replace the sample IDs and AWS
profile, then keep the Azure or Cloudflare targets you want to test. Run it
with `--engine rust --dry-run` and credentials for your selected providers.
Install Python extras for any SDK-backed Python tasks.

Both engines write `summary.json`, `results.jsonl`, and per-target JSON under
`results/<config-stem>/<run-id>/`. Configured post-processors can add reports to
the same directory. Reruns create a fresh run directory and preserve dry-run
from the selected failure records. The `engine` field identifies the scheduler
in the summary, each target file and every JSONL record. Mixed runs report
`mixed` in the summary and `rust` or `python` per target. A Rust scheduler
can still call a Python task or processor.

Check `provider_engine` on the target and JSONL records and `task_engine` on
each task, including tasks directly under a target. Each target in
`summary.json` lists the task engines used in `task_engines`. Each appears
once, in the order `rust`, `python`, `external`. Failed calls count as
invocations. Skipped tasks have a null engine. If no tasks ran, the list
is empty. Standalone executables whose language is unknown use `external`.
When configured, the `processors` list gives each processor's name,
`processor_engine` and status.
Older results may omit these fields.

The offline tests cover CLI dispatch, artifact parity, and native HTTP operations.
Build the workspace first so the integration tests can launch the engine and plugin:

```powershell
cargo build --release --locked --manifest-path rust/Cargo.toml --workspace
.venv/Scripts/python.exe -m pytest -o addopts='' rust/tests -q
cargo test --release --locked --manifest-path rust/Cargo.toml --workspace
```

### CI and release verification

On pull requests and pushes to main, `rust.yaml` builds the workspace and runs
`bash rust/tests/run-integration.sh` on Linux, macOS, and Windows.

During publication, `rust.yaml` handles formatting, Clippy, and Rust tests.
`wheels.yaml` runs the same integration suite on all five release platforms
using the CLI and engine installed from each standalone archive. The example
plugin is a test fixture and stays out of the archive. Installed wheels get
separate smoke tests. Both workflows must pass before publication.

To rehearse this without publishing, run **Build and test wheels** in GitHub
Actions with **test-archives** enabled.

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
`ANVIL_RUST_ENGINE` to use a different binary. Rust selects an interpreter only for workflows
that require Python workers. The example explicitly limits the live run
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
`max_parallel_regions` limits active regions within each account, accepts 1–8,
and defaults to 1.
Tasks within one region obey their dependency order. Target reports keep account and
region order. JSONL groups entities and their tasks in completion order. Each region owns its SDK
session and creates an EC2 client only when needed. Python and executable task
workers start on demand and are reused. More active regions can increase the
number of workers, up to the number of concurrently executing region slots
per executable.

The Rust CLI collects completion events from the engine. It appends each
entity to `results.jsonl` and records the byte range in `execution.jsonl`
after flushing the rows. The final target writer reads back one block at
a time. Direct engine clients continue to receive full target-result JSON.
See [interrupted run recovery](../README.md#results) for rerun behavior. An individual task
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
