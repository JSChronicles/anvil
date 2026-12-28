# anvil

<a name="readme-top"></a>

<!-- PROJECT SHIELDS -->
[![pytest][pytest-badge]][pytest-url]
[![ruff][ruff-badge]][ruff-url]
[![prek][prek-badge]][prek-url]



<!-- PROJECT LOGO -->
<br />
<div align="center">
  <img src="images/anvil-logo.png" alt="Anvil logo" width="236">

  <h3 align="center">README</h3>

  <p align="center">
    <a href="https://github.com/JSChronicles/anvil"><strong>Explore the docs</strong></a>
    <br />
    <a href="https://github.com/JSChronicles/anvil/issues/new?labels=Bug%2CNeeds+Triage&projects=&template=bug.yaml&title=%5BBUG%5D+%3Ctitle%3E">Report Bug</a>
    |
    <a href="https://github.com/JSChronicles/anvil/issues/new?labels=enhancement%2Cfeature+request&projects=&template=feature.yaml&title=%5BFEATURE%5D%3A+">Request Feature</a>
  </p>
</div>

## Introduction

Anvil runs YAML workflows across cloud and service fleets. The standalone CLI and native wheels start in Rust. Native workflows can run without Python. Keep task logic in Rust or plain Python modules, and let the engine handle authentication, target resolution, dependency ordering, bounded concurrency, and structured results. The current runtime supports 1Password, AWS, Azure, Cloudflare, Datadog, GCP, GitHub, GitLab, JFrog Artifactory, and PagerDuty through the same provider-neutral contracts.

For complete Anvil documentation, see the
[Anvil documentation hub](https://opsfoundry.dev/anvil/).

Key references:

- [Configuration](https://opsfoundry.dev/anvil/configuration/)
- [Providers](https://opsfoundry.dev/anvil/providers/) and
  [provider profiles](https://opsfoundry.dev/anvil/provider-profiles/)
- [Built-in tasks and processors](https://opsfoundry.dev/anvil/built-in-components/)
- [Task contract](https://opsfoundry.dev/anvil/task-contract/) and
  [task workflows](https://opsfoundry.dev/anvil/task-workflows/)
- [CLI and results](https://opsfoundry.dev/anvil/cli/)
- [Extension best practices](https://opsfoundry.dev/anvil/extension-best-practices/)
- [Complete examples](https://opsfoundry.dev/anvil/examples/)

### Why Anvil?

Anvil is built for teams that need repeatable cloud workflows, such as inventory, validation, enforcement, cleanup, and reporting, to run consistently across provider targets and regions.

- Declarative orchestration
  - Define execution in reusable YAML instead of one-off scripts.
  - Configure provider targets, regions, tasks, task dependencies, dry runs, fail-fast behavior, and concurrency in one place.
- Multi-target by default
  - AWS can discover active organization accounts and enabled regions, with include/exclude filtering.
  - Azure subscriptions and GCP projects can run from explicit IDs or provider
    discovery.
  - Cloudflare preserves account and zone boundaries, GitLab preserves group and
    project boundaries, and Datadog and PagerDuty execute at organization or
    account scope without forcing cloud-specific hierarchy concepts.
- Parallel execution and caching
  - Control concurrency at the target, account, and region levels. See [Caching and reuse](https://opsfoundry.dev/anvil/execution-model/#cache-and-reuse-boundaries).
- Shared discovery and session reuse
  - Validate targets, discover supported provider metadata, and reuse session/runtime state before execution.
- Task isolation
  - Write tasks as simple Python files with a `run(...)` function.
- Built-in tasks
  - Use provider-package tasks for common AWS operations and universal tasks
    where they apply.
  - Provider-owned task package entry points can add universal tasks or tasks
    for any discovered provider.
- Structured output and safer operations
  - Record structured results at task, account/target, target group, and engine levels.

## Usage
> [!TIP]
> It is recommended to use the [foundry-anvil-template](https://github.com/JSChronicles/foundry-anvil-template).
>
> The template exposes project-local processors without forking Anvil.
>
> If you do not need/want the full Anvil framework and only want a simple starting point for small AWS Organization tasks, see: [`templates/aws_multi_account_template.py`](https://opsfoundry.dev/anvil/examples/#standalone-aws-multi-account-template)


Native macOS wheels and standalone binaries require macOS 26 or later on Apple Silicon or Intel.

For a standalone installation, use the [Unix installer](scripts/install-anvil.sh) or [Windows installer](scripts/install-anvil.ps1) with a release that includes native archives. For Python extensions, use the same YAML and install the SDKs and plugins in a virtual environment.

1. Install Anvil with the provider SDKs you need:
   1. The base install includes the Anvil CLI without optional provider SDKs:
      `uv pip install anvil`
   1. Install the provider extras you need, such as:
      `uv pip install "anvil[aws]"` or `uv pip install "anvil[azure]"`
   1. Install every optional provider dependency with:
      `uv pip install "anvil[all]"`
   1. Source checkout users should sync the matching uv extra instead, such as
      `uv sync --extra aws`, or use `uv sync --extra all` for every provider
1. When using the uv tool, there are several ways to run and install dependencies. Here are only a couple examples:
1. uv sync:
   1. Sync the project's dependencies with the environment: uv sync
   1. Activate the virtual environment: .venv\Scripts\activate
1. uv run:
   1. Run a command in the project environment.: `uv run example.py <args>`
      1. uv run anvil run --config-file ./yaml/orgs.yaml
   1. Note that if you use uv run in a project, i.e. a directory with a pyproject.toml, it will install the current project before running the script.


See [Azure WAF inventory](examples/azure-waf-inventory.yaml) for the six subscription tasks and combined AWS, Azure and Cloudflare report.

### Choosing a workflow scheduler

Run the same YAML with either scheduler. If you omit `--engine`, the
installation determines which scheduler runs the workflow.

| How you run Anvil | Default scheduler |
| --- | --- |
| Standalone CLI or native wheel | Rust |
| Python launcher with a local Rust CLI build | Rust |
| Portable Python installation without a Rust CLI | Python |

To select a scheduler explicitly, use `--engine rust` or `--engine python`.
The Rust scheduler requires the native engine. The Python scheduler requires
an interpreter with Anvil installed.

```console
anvil run --config-file examples/29-pagerduty-simple-account.yaml --engine rust
anvil run --config-file examples/29-pagerduty-simple-account.yaml --engine python
```

Rust schedules the workflow even when a component needs a Python worker.
For a standalone installation, set `ANVIL_PYTHON` to the interpreter in
the environment containing Anvil and your plugins. Anvil does not restart
a partially executed workflow under another scheduler after a failure.

### Tuning Python tasks on the Rust scheduler

For each AWS target, the Rust scheduler starts Python task workers on
demand and reuses up to **16** across accounts and regions. For example,
`max_workers: 10` and `max_parallel_regions: 4` allow up to 40 concurrent
account and region combinations. At most 16 can run Python tasks at once
by default. Native Rust tasks and external executables retain their
existing concurrency limits.

Set `ANVIL_MAX_PYTHON_WORKERS` to a positive integer to change the limit
per AWS target. Lower it to reduce memory use for short tasks. For tasks
that spend most of their time waiting on network requests, try a higher
limit and compare elapsed time and memory with the same workflow. Setting
it to 40 in the example above allows all 40 combinations to run Python
tasks concurrently. Concurrent targets each have their own pool.

### Running without Python

The standalone binaries include the built-in Rust providers, tasks and
processors. Run `anvil list` with the selectors below to check the installed
build. If Anvil finds a Python environment, the listing also includes its
extensions. A successful configuration check alone does not guarantee
Python-free execution.

Authentication can affect the execution route. GitHub App authentication
and credentials from `.netrc` or the GitHub CLI require Python. Native
1Password tasks require the official `op` executable on `PATH`. Without it,
Anvil can fall back to the Python SDK. See [Inventory and archive tasks](#inventory-and-archive-tasks).

```console
anvil list --providers
anvil list --tasks
anvil list --processors
anvil validate --config-file examples/29-pagerduty-simple-account.yaml
```

### Python provider dependencies

Anvil checks Python dependencies once per provider set before running tasks.
Use an interpreter with Anvil installed and enable automatic setup to let
Anvil install missing SDKs.

```console
anvil run --config-file ./yaml/orgs.yaml --dependencies auto --progress bar --benchmark
```

| Mode | Behavior |
| --- | --- |
| `check` | Use installed packages or a matching private cache. Stop before execution if a requirement is missing. |
| `auto` | Also let uv install missing requirements together in a private directory. |
| `off` | Skip preparation and rely on your Python environment. |

The flag overrides `ANVIL_DEPENDENCIES`. The default is `check` unless you set
`ANVIL_DEPENDENCY_DIR`, which selects a managed cache and defaults to `auto`.
The standard cache location is `~/.cache/anvil/dependencies`. Use a directory
only you can write to. Installing SDKs leaves the interpreter's packages unchanged.

Anvil reads provider extras from installed Anvil and provider plugin metadata.
Workflow YAML selects providers and cannot supply package specifications. Only
enable installation for trusted plugins and package indexes. Anvil checks declared
package versions. Authentication and SDK imports can still fail separately.

The same modes apply to `validate --auth` and `results --rerun`.
Native-only Rust workflows skip Python setup entirely.

### Provider virtual environments

With `--dependencies auto`, uv creates a reusable virtual environment for
missing SDKs. If the installed packages already meet all provider requirements,
Anvil skips environment creation.

The Rust CLI starts Python workers with the virtual environment's interpreter.
The Python CLI keeps its current interpreter and places the environment's
packages first on the import path. Workers can still access the host's Anvil
installation, plugins and existing packages.

### Finding uv

When installation or refresh is needed, Anvil looks for uv 0.14.0 or newer
on PATH, then a private copy under `<dependency directory>/.tools/`. If
neither is usable, Anvil downloads the pinned uv 0.14.0 wheel directly from
PyPI's file host, verifies its SHA-256 against the bundled platform digest
and installs only the uv binary. This leaves system PATH unchanged.

Set `ANVIL_UV_DOWNLOADS=never` to require an existing uv installation.
`UV_OFFLINE=1` and `UV_NO_INDEX=1` also disable the uv download. For a
private mirror, provision uv on PATH or disable the download. Cache hits,
check-only runs, cleanup and dry-run previews never download uv.

### Maintaining the Python provider cache

Preview which private installations are eligible before making changes.

```console
anvil cache gc --dry-run
anvil cache gc --days 60 --dry-run
anvil cache clean --dry-run
anvil cache refresh --dry-run
```

- `anvil cache gc` removes inactive provider environments unused for at least
  30 days. Use `--days` with a positive whole number to change the cutoff.
  Anvil measures elapsed 24-hour periods since it last created, refreshed or
  reused the environment. Each of these actions updates the ownership marker's
  modification time. Previewing or collecting entries leaves this time unchanged.
- `anvil cache clean` deletes all recognized inactive entries under the configured
  provider cache, including older runtime versions. Subsequent runs may need
  `--dependencies auto` to reinstall missing SDKs.
- `anvil cache refresh` rebuilds compatible inactive entries using uv and the
  requirements declared by the installed Anvil and provider plugins. The
  selected interpreter, Anvil version and requirements must match the entry.
  Versions can change within the declared ranges. Each replacement is staged
  and verified before switching. With `UV_OFFLINE=1`, uv uses local sources
  and its existing cache. A failed installation leaves that entry intact.

All three commands require Python with Anvil installed. They skip entries used by
live Anvil processes on the same machine. Use a private local directory for
`ANVIL_DEPENDENCY_DIR`. These commands skip unmarked directories and leave
unrelated files, the host Python environment, the private uv binary and uv's
global cache in place. Cache maintenance runs only when requested.

### Commands

There are multiple global commands:
```console
anvil cache     # Collect stale environments, clean or refresh the provider cache
anvil --version  # Print the installed Anvil version
anvil list      # List available tasks, processors, and providers
anvil validate  # Inspect environment health or run focused validation checks
anvil run       # Execute YAML-defined workflows
anvil results   # Query JSONL results and rerun failures
```

### Container image

The official batteries-included OCI image is published publicly to GitHub
Container Registry with every first-party provider dependency installed. It
uses the existing Anvil CLI directly and does not include cloud CLIs, Terraform,
kubectl, or other unrelated operator tooling.

Run a specific release locally with Docker or Podman:

```console
docker run --rm ghcr.io/jschronicles/anvil:<version> --version
```

Mount the working directory to make configuration available and retain results:

```console
docker run --rm \
  --volume "$PWD:/workspace" \
  ghcr.io/jschronicles/anvil:<version> \
  run --config-file /workspace/anvil.yaml
```

Anvil writes run output beneath `/workspace/results`. The mounted directory must
be writable by the image's non-root user (UID and GID `10001`). Supply cloud and
service credentials at runtime through environment variables, workload identity,
managed identity, or read-only credential mounts; never add credentials to an
image. Provider profiles can be mounted at `/home/anvil/.anvil/anvil.toml` or
selected with `ANVIL_CONFIG`.

Stable releases publish exact and minor tags plus `latest`. Starting with Anvil
1.0, releases also publish a major tag. Prereleases publish only their exact tag.
For reproducible deployments, pin the image digest reported by GHCR.
The publication workflow verifies anonymous access; repository administrators
must set the GHCR package visibility to public if it does not inherit the public
repository visibility on its first publication.

Example AWS task configuration:

This executes the configured targets and tasks, then writes structured results under `./results`.

```console
anvil run --config-file ./yaml/orgs.yaml
```

Interactive terminals show a live provider-target table while work is running.
Logs remain visible above the table. Progress is disabled automatically for CI
and redirected output, which retain normal line-oriented logging. Use
`--progress bar` to force the live display or `--progress off` to disable it.
The table shows each target's effective dry-run setting as `true` or `false`.

Python and Rust log the start and outcome of each target's authentication
check. A deferred check means the provider validates credentials at runtime.
During a run, discovery logs the number of execution targets selected after
filtering. Providers that enumerate candidates also log the count before
filtering. These events identify the target and provider without including
credentials.

```yaml
# orgs.yaml example
schema_version: 2

targets:
  - name: smoke
    provider:
      name: aws
      mode: organization
      options:
        profile: root
    tasks:
      - name: noop
```

Example Azure task configuration:

```yaml
schema_version: 2

targets:
  - name: azure-subscriptions
    provider:
      name: azure
      mode: subscriptions
      options: {}
    include:
      - 00000000-0000-0000-0000-000000000000
    regions:
      - eastus
    tasks:
      - name: count_resource_groups
```

See [more provider configurations](https://opsfoundry.dev/anvil/examples/) for
simple, multi-target, include/exclude, and advanced YAML files for every
provider.


------------------------------


### PagerDuty

Set `PAGERDUTY_API_TOKEN` and start with the
[account inventory example](examples/29-pagerduty-simple-account.yaml).
The native provider supports `list_service`, `list_team`, `list_user`,
`list_escalation_policy` and `remove_user`. The example only lists services.

The native provider defaults to `https://api.pagerduty.com`. Set
`provider.options.api_url` to `https://api.eu.pagerduty.com` for the EU
or to another trusted HTTPS origin for your region. **The configured host
receives your credentials.** Both token and bearer authentication support
an optional port and trailing slash. Keep the workflow region set to
`global`. URLs containing credentials, a non-root path, a query or a
fragment fail native validation without falling back to another endpoint.

### JFrog Artifactory

The four inventory tasks run natively. For Python execution, install with
`uv sync --extra jfrog-artifactory` from a source checkout or
`uv pip install "anvil[jfrog-artifactory]"`. Set `JFROG_ACCESS_TOKEN` to an
Artifactory access token with repository read access. Configure the HTTPS
Artifactory service URL in `provider.options.url` and use provider name
`jfrogartifactory` with mode `instance`.
The `list_repository` task inventories repositories visible to the token.
Set target-level `include` or `exclude` to a list of repository keys to
filter that inventory. Anvil reports unknown or inaccessible keys as errors.
See the [Artifactory example](examples/33-jfrog-artifactory-instance.yaml).

| Task | Metadata filters |
| --- | --- |
| `list_artifact` | `repositories`, `path_prefix`, `max_results` |
| `list_build` | `builds`, `max_results` |
| `list_permission` | `repositories`, `permissions`, `max_results` |

Repository metadata filters narrow the target's repository selection. Build
inventory uses build names because Artifactory stores build-info separately.

### 1Password

#### Provider credentials

Anvil resolves `op://` references with the Rust
[onepassword-sdk 0.4.0](https://crates.io/crates/onepassword-sdk/0.4.0).
This works in native providers and through the bundled Rust engine for Python
providers. Source checkouts need a matching engine built with
`cargo build --release --locked --manifest-path rust/Cargo.toml`. If needed,
set `ANVIL_RUST_ENGINE` to its trusted absolute path.

Keep your existing provider profile and YAML. Replace just the **value** of
the selected credential environment variable. For example, inject
`OP_CONNECT_TOKEN` from your secret store and set the following variables.

```sh
export OP_CONNECT_HOST=https://connect.example.org
export ANVIL_OP_BACKEND=connect
export PAGERDUTY_API_TOKEN='op://Production/PagerDuty/token'
```

The matching target uses the usual variable name.

```yaml
schema_version: 2
targets:
  - name: incident-response
    provider:
      name: pagerduty
      mode: account
      options:
        token_env: PAGERDUTY_API_TOKEN
    tasks:
      - name: list_user
```

For a service account, install the official 1Password CLI (`op`) on a trusted
`PATH`, inject `OP_SERVICE_ACCOUNT_TOKEN`, and set
`ANVIL_OP_BACKEND=service-account`. The SDK uses `op read`. Connect needs
both `OP_CONNECT_HOST` and `OP_CONNECT_TOKEN` and does not require `op`.
Anvil selects the sole configured backend automatically. If both are present,
set `ANVIL_OP_BACKEND` explicitly. Explicit selection ignores the other
backend's credentials. OAuth settings are unused.

Provider options, profiles, default variable names and fallback order still
select the credential source. A literal value needs no 1Password setup.
A selected reference that fails stops authentication. Anvil never falls back
to another token after that failure. Use `op://vault/item/section/field` to
disambiguate fields. For a Connect attachment, use a UTF-8 value such as
`op://Production/GitHub/app.pem?attr=content` in the GitHub App
`private_key_env` variable. Credential attachments are limited to 1 MiB.

| Provider | Supported sources for references |
| --- | --- |
| PagerDuty, JFrog Artifactory, GitLab | Token environment variable |
| GitHub | Token or Python GitHub App private key environment variable |
| Cloudflare | API token or key and email environment variables |
| Datadog | API and application key environment variables |
| Azure | Explicit client secret or native `AZURE_CLIENT_SECRET` |

AWS, GCP and Azure default credential chains stay with their provider SDKs.
Keep references out of logs and workflow metadata. Anvil resolves credentials
on demand, reuses the client and individual field reads within an engine
process, and does not write resolved values to disk or to the parent
environment. Restart long-running workers after rotating credentials.

Use `anvil validate --config-file workflow.yaml` for offline schema checks.
To check required references without calling the target provider, pass
environment **names** to the engine from your build or installation.

```sh
rust/target/release/anvil-rust-engine validate-secrets PAGERDUTY_API_TOKEN
anvil validate --auth --config-file workflow.yaml
```

The second command also runs the provider's usual authentication check.
Normal runs need neither preflight. If the CLI is unavailable, verify that
`op` is installed for the account running Anvil. For Connect use HTTPS
(loopback HTTP is allowed for testing). Check the token on HTTP 401, vault
access on 403, and retry later on 429. The SDK manages retries with a
30-second timeout and up to three retries where supported. Check the host
and network for transport failures. Use unique IDs for duplicate names and
verify the requested field exists and has a nonempty value.

#### Inventory and archive tasks

The Rust engine uses the official [1Password CLI](https://www.1password.dev/cli/get-started/)
for service account authentication, vault and item summaries, and archiving.
Install `op` on `PATH` for Python-free execution. If `op` is unavailable,
Anvil can use the Python provider with the 1Password SDK installed. Select
`--engine python` to use that SDK explicitly.

For Python support, install with `uv sync --extra 1password` from a source
checkout or `uv pip install "anvil[1password]"`. Set `OP_SERVICE_ACCOUNT_TOKEN` to a
1Password service account token with read access to the vaults you want to
inventory. Use mode `account` and run `list_vault` to collect vault IDs and
titles. Use those IDs in `list_item` to inventory active items in selected vaults. It records
item IDs, titles, categories, states, tags, and timestamps while excluding
item fields and secret values.

```yaml
tasks:
  - name: list_item
    metadata:
      vaults: [YOUR_VAULT_ID]
      categories: [Login]
      tags: [production]
```

`list_item` also accepts `items` (exact item IDs) and `titles` (exact
titles). Category matching is case-insensitive. Each item must match every
supplied filter and have all requested tags.

Put an `include` or `exclude` list of vault IDs on an `account` target to
limit both `list_vault` and `list_item` to those vaults. With either filter,
`list_item` uses the selected vaults automatically.

Use `mode: vaults` to produce a separate Anvil execution result per vault.
It accepts the same target filters and discovers all visible vaults when both
are omitted.

See the [account example](examples/34-1password-account.yaml) and the
[vault selection example](examples/35-1password-vaults.yaml).

`detect_stale_item` reports active items whose last modification exceeds
`max_age_days` (90 by default). Use `vaults` in account mode and optional
`categories` and `tags` to narrow the findings. The results are compatible
with the `sarif_report` processor.

`archive_item` requires one selected vault and explicit item IDs in
`metadata.items`. To preview, set `dry_run: true` on the target or use
`--dry-run`. Items already archived are reported without another write.

### Provider profiles

Anvil provider profiles are optional for 1Password, Cloudflare, Datadog, GitHub,
GitLab, JFrog Artifactory, and PagerDuty. Anvil checks these sources in order
and uses the first match.

1. The path set by `ANVIL_CONFIG`.
2. `./pyproject.toml` when it defines `[tool.anvil.providers]` or a subtable.
3. `./anvil.toml` when it exists.
4. `./.anvil/anvil.toml` when it exists.
5. `~/.anvil/anvil.toml` when it exists.

Project paths are relative to the current working directory. If you used the
previous default `~/.anvil/config.toml`, rename it to `~/.anvil/anvil.toml`.
AWS, Azure, and GCP use their provider-native credential configuration.

When neither a named profile nor inline profile fields are configured, Anvil
first applies `providers.<provider>.default` when that table exists. If it does
not exist, the provider uses its normal environment variables, SDK credential
chain, workload identity, or other native fallback where supported. Profiles
are namespaced by provider and profile name:

```toml
[providers.cloudflare.security]
api_token_env = "CLOUDFLARE_SECURITY_TOKEN"

[providers.github.work]
token_env = "GITHUB_WORK_TOKEN"
api_url = "https://api.github.com"

[providers.gitlab.default]
token_env = "GITLAB_TOKEN"
url = "https://gitlab.example.com"
```

In `pyproject.toml`, use table names such as
`[tool.anvil.providers.github.work]`.

These fields identify environment variables or provider-native credential
locations; they do not contain the credentials themselves. Set the referenced
variables through your shell, CI secret store, or runtime environment.

Select a named profile with `provider.options.profile`. A profile named
`default` is selected automatically when the target does not provide inline
authentication or connection options. The following target fragments omit
unrelated fields with `# ...`.

Cloudflare uses the named `security` profile while keeping its resource
selector inline:

```yaml
provider:
  name: cloudflare
  mode: zones
  options:
    profile: security
    account_id: '11111111111111111111111111111111'
# ...
```

GitHub references the named `work` profile:

```yaml
provider:
  name: github
  mode: repositories
  options:
    profile: work
# ...
```

GitLab uses `providers.gitlab.default` because no profile or inline connection
fields are configured:

```yaml
provider:
  name: gitlab
  mode: projects
  options: {}
# ...
```

A named profile cannot be combined with inline profile fields such as
`token_env`, `api_url`, or `url`. Resource selectors that do not belong to the
profile remain inline, as shown by Cloudflare's `account_id`. Each provider
continues to validate its own supported profile and target options.

See [Provider profiles](https://opsfoundry.dev/anvil/provider-profiles/) for
default-profile behavior, supported fields, and multi-account or multi-endpoint
patterns.

### Provider task packages
> [!NOTE]
> Duplicate task names across all packages and plugins applicable to the selected provider are rejected as ambiguous.
>

Task compatibility is determined by package location.

See the [built-in component catalog](https://opsfoundry.dev/anvil/built-in-components/)
for the tasks shipped by each provider. For invocation IDs, task-to-task result
sharing, `always_run`, partial recovery results, and scope-aware dependencies,
see [Task workflows](https://opsfoundry.dev/anvil/task-workflows/).

- `anvil.providers.tasks.<task>` is universal and can run for any provider.
- `anvil.providers.<provider>.tasks.<task>` runs only for the provider named by
  that package segment.

Use target `dry_run: true` to review planned removals before execution.


### Built-in Rust components

Cargo discovers components by path when building the workspace. Use the
component name for the directory or file stem. Prefix private helpers with
`_`. Adding, renaming or deleting a component takes effect on the next build.

| Component | Path under `rust/crates/` | Contract |
| --- | --- | --- |
| Provider | `engine/src/providers/<provider>/provider.rs` | Implement `Driver` on the provider's `Handle`. Keep credentials and shared sessions here. Optional CLI profile settings live in `profile.rs`. |
| Provider task | `engine/src/providers/<provider>/tasks/<task>.rs` | Declare `SPEC` with the task scope and implement async `run` with the shared session. |
| Universal task | `engine/src/providers/tasks/<task>.rs` | Declare `TASK_SCOPE` and implement `run` with the invocation. |
| Processor | `cli/src/processors/<processor>.rs` | Declare `DEFAULT_OUTPUT` and implement `run` for the saved results. |

For example, add a provider task by placing `check_policy.rs` in
`engine/src/providers/<provider>/tasks/`. Use an existing task in that
folder as a signature example. Declare its frequency with `TaskSpec::new`
and choose `Scope::Region`, `Scope::Target` or `Scope::ConfiguredTarget`
as supported by the provider. Cargo generates the module references and
checks the handlers. A provider task cannot shadow a universal task.

```console
cargo build --release --locked --workspace --manifest-path rust/Cargo.toml
anvil list --providers
anvil list --tasks
anvil list --processors
anvil validate --providers --tasks --processors
```

Use the newly built `rust/target/release/anvil` for these commands. No
registration step is required.

### External Rust components

For development, set `ANVIL_DEV_ROOT` to a trusted folder containing
`providers/` or `processors/`. Use the same provider, task and processor
paths as above, relative to that folder. External components are executable
programs with a separate protocol. See the [working folder examples](rust/tests/test_folder_components.py)
for provider, task and report inputs and outputs.

Use `anvil_task_contract::log("INFO", message)` for Rust diagnostics.
The [example task executable](rust/examples/noop-plugin/src/main.rs) logs
each invocation on stderr and reserves stdout for the worker protocol.
Recording an action alone does not print a log message.

The CLI compiles selected Rust sources on demand with Cargo. A CLI built
in its own checkout also searches `src/anvil` by default. An empty
`ANVIL_DEV_ROOT` disables source discovery. For deployment, the existing
`anvil build-components --output DIRECTORY` command exports executables
to a new directory. Set `ANVIL_COMPONENT_ROOT` to that directory on the
destination host. Compiled extensions require no Rust toolchain at runtime.
Use only trusted component roots, since validation and execution can run
code from them.

### Testing component parity

After building the workspace, run `pytest -o addopts= rust/tests -q` with
the provider dependencies installed. See [the integration runner](rust/tests/run-integration.sh)
for the extras used in CI. The summary counts successful comparisons in
the selected tests. Use `-v` to show the names of uncovered tasks.

- Discovery checks compare the standalone listing with the source layout
  and the Python loaders.
- Preflight checks use shipped provider examples. Scheduler checks compare
  task scope, dependencies, dry runs and partial failures with offline callbacks.
  For every shared task, both schedulers must deliver the expected log levels,
  messages and counts per execution target and region. Skipped callbacks must
  emit nothing.
- Each shared provider gets lifecycle logging checks. Offline drivers exercise
  authentication failure, discovery failure and filtered selection. AWS uses
  its own scheduler against a local API fixture.
- Direct comparisons exercise both task implementations using local services,
  SDK doubles or the test-only Rust harness. They check structured results,
  actions and errors. The SDK harness compares log levels, messages and counts
  separately for each task. Paired CLI runs compare diagnostics independently
  of concurrent task order. Python fallback cannot count as native coverage.

A new task gets discovery and scheduling checks automatically when both
implementations exist. A new provider needs an example target for preflight.
Extend the offline fixtures when a component needs an API operation or
scenario they do not cover. Direct comparisons cover only the scenarios exercised.

To run the optional offline memory benchmark, set `ANVIL_SCALE_OUTPUT` to
a new JSON path and use the benchmark package for mixed-engine tasks.

```console
uv run --locked --extra aws --with ./benchmarks/plugin --with psutil python -m pytest -o addopts= rust/tests/test_memory_scaling.py -q
```

### Extension package discovery

Tasks, processors, and providers are discovered from package folders. Adding a
public module or provider folder to an already registered package does not
require another entry-point declaration. Discovery records names and sources
without importing child implementations; normal execution imports only the
selected components. Duplicate names are rejected as ambiguous and report every
conflicting source.

See [Extension best practices](https://opsfoundry.dev/anvil/extension-best-practices/)
for package layouts, current entry-point groups, provider factories, and
implementation guidance. See the
[Task contract](https://opsfoundry.dev/anvil/task-contract/#task-packages-and-discovery)
for task compatibility, lazy discovery, and ambiguity behavior.

The [Provider reference](https://opsfoundry.dev/anvil/providers/) documents all
stock provider modes, authentication options, target selectors, locations, and
validation behavior and includes a focused configuration example for every
provider.

See [Selectors and regions](https://opsfoundry.dev/anvil/selectors-and-regions/)
for exact `include`, `exclude`, `all`, glob, `management`, and `payer` rules.

For [delegated-administrator patterns](https://opsfoundry.dev/guides/aws/programmatic-account-access/#delegated-admin-security-access),
keep the base session on the delegated-admin profile. Anvil uses that base
session directly for the delegated-admin account if it appears in Organizations
discovery, and assumes `role_name` in every other selected account, including
the management/payer account. AWS organization targets accept `management` and
`payer` as case-insensitive aliases for that account in `include` and `exclude`
filters.

```yaml
schema_version: 2

targets:
  - name: security
    provider:
      name: aws
      mode: organization
      options:
        profile: delegated-admin-security
        role_name: SecurityAuditRole
        role_session_name: anvil-security-audit
    regions:
      - us-east-1
    include:
      - management
    tasks:
      - name: noop
```

`role_session_name` controls the AWS STS session name used when Anvil assumes
`role_name`. It defaults to `org-account-access-role` when omitted.

For third-party or multi-customer access, set `external_id` to the value required
by the target role's `sts:ExternalId` trust-policy condition. Anvil passes it to
STS only when configured; ordinary access within one AWS Organization generally
does not require it.

------------------------------


### Results

`anvil results` queries completed run output without rerunning cloud work. Use it
to filter historical JSONL results by target, account, region/location, task, or
status, emit JSON/JSONL for automation, rerun failed work, or run a processor
against a completed results directory. When a run has failures, Anvil prints
ready-to-use `anvil results` commands that point at the affected run's
`results.jsonl` file so you can inspect or rerun the failed execution targets.

Anvil appends each completed account or other entity to `results.jsonl`,
followed by its tasks. The final target reports retain their usual order.
During a run, `execution.jsonl` tracks planned entities, starts and completed
blocks. Anvil removes it after all planned entities have results and the
reports are saved, even when some tasks failed.

If a run stops early, keep both JSONL files together. Inspect the failed
and unfinished work, then preview a rerun in a new run directory.

```console
anvil results --status failed --results-file results/inventory/<run-id>/results.jsonl
anvil results --status failed --results-file results/inventory/<run-id>/results.jsonl --rerun --dry-run
```

Unfinished entities appear as `interrupted`. Use `--jsonl` to see whether
`recovery_state` is `not_started` or `unconfirmed`. An unconfirmed operation
may already have changed resources. Anvil blocks a live retry of that work.
Verify the actual state before running a separately scoped command. Reruns
are also blocked while the writer is active or if the interrupted run's
configuration file changed.

Recovery covers entities recorded after discovery. It cannot infer accounts
that discovery never returned or recover individual tasks within an unfinished
account. Standalone configured-target tasks are saved with the target. The
journal handles process interruptions and does not guarantee recovery from
power loss or storage failure.

See more at [Common result queries](https://opsfoundry.dev/anvil/cli/#results)
and [Rerun failures](https://opsfoundry.dev/anvil/cli/#rerun-failures).

### Validation

Use `anvil validate` before a run to inspect the local environment or perform
one or more focused checks without running tasks:

```console
anvil validate
```

With no switches, `anvil validate` prints offline diagnostics for the current
Anvil environment, including Python and Anvil versions, optional provider
dependency availability, provider/task/processor discovery, local auth source
hints, and result path state. It does not call cloud APIs, validate live access,
or run tasks.

Validate a YAML config file offline:

```console
anvil validate --config-file ./yaml/orgs.yaml
```

This parses the config, validates schema and target shape, and checks CLI
override semantics without checking credentials or calling provider APIs.

Run focused validation categories:

```console
anvil validate --tasks --processors --auth --config-file ./yaml/orgs.yaml
```

`--tasks` and `--processors` validate discovery, keyword-only callable
signatures, and operator-facing detail documentation. Validation rejects
additional required parameters that Anvil cannot supply at runtime.
`--providers` validates the provider contract. `--auth` validates cloud access
for the configured targets after loading and validating the config file.

See more at [Task validation](https://opsfoundry.dev/anvil/task-contract/#validation).

### Processors

Processors run after a target finishes and turn Anvil results into reports or
integration artifacts. Use them for formats that should stay outside task logic,
such as HTML, SARIF, Markdown, JSON summaries, tickets, or notification payloads.
Processor modules expose a documented keyword-only
`run(*, context, output, metadata)` callable. `context.target_results` is the
canonical result collection; target-level runs additionally set
`context.target_name`, from which `target_result` and `target_result_path` are
derived. Treat context data and processor metadata as invocation snapshots.
Target `post_run` processor output is written under the run's `reports`
directory, so `output: smoke.html` becomes `<run_dir>/reports/smoke.html`.

Use `html_report` when you want a self-contained, human-readable report for a
completed target:

```yaml
schema_version: 2

targets:
  - name: smoke
    provider:
      name: aws
      mode: organization
      options:
        profile: root
    regions:
      - us-east-1
    tasks:
      - name: noop
    post_run:
      - processor: html_report
        output: smoke.html
        run_on_failure: true
```

Use `sarif_report` when `detect_` tasks return `sarif_findings` and you want a
SARIF 2.1.0 report for code-scanning or security tooling:

```yaml
schema_version: 2

targets:
  - name: lambda-runtime-audit
    provider:
      name: aws
      mode: organization
      options:
        profile: root
    regions:
      - us-*
    tasks:
      - name: detect_deprecated_lambda_runtimes
    metadata:
      runtimes:
        - python3.8
        - nodejs16.x
    post_run:
      - processor: sarif_report
        output: lambda-runtimes.sarif
        run_on_failure: true
```

See more at [HTML result reports](https://opsfoundry.dev/anvil/cli/#processors),
including examples for separating target-level reports or combining a completed
run into one HTML report.

To build a custom processor, see
[Extension best practices](https://opsfoundry.dev/anvil/extension-best-practices/#build-a-processor).


## Example Benchmarks

Compare Python, Rust and mixed execution on the
[AWS performance dashboard](https://opsfoundry.dev/anvil/benchmarks/).

To measure concurrency behavior, the engine was tested across 3 organizations with a combined 260 accounts using the `count_vpc` task. The comparison below shows the same kind of work moving from sequential execution to organization-level parallelism and then to account-level parallelism.

The fastest measured run in this benchmark completed 260 accounts in about 1m 35s for 1 region, compared with a 3h 15m manual sequential estimate at 45 seconds per account. With 2 regions, the parallel account run completed in about 2m 48s.

<p align="left">
  <img src="images/count-vpc-grouped-comparison.png" alt="count_vpc runtime comparison" width="1200" height="600">
</p>



<!-- MARKDOWN LINKS & IMAGES -->
[pytest-badge]:https://github.com/JSChronicles/anvil/actions/workflows/pytest.yaml/badge.svg?branch=main
[pytest-url]:https://github.com/JSChronicles/anvil/actions/workflows/pytest.yaml
[ruff-badge]:https://github.com/JSChronicles/anvil/actions/workflows/ruff.yaml/badge.svg?branch=main
[ruff-url]:https://github.com/JSChronicles/anvil/actions/workflows/ruff.yaml

[prek-badge]:https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/j178/prek/master/docs/assets/badge-v0.json
[prek-url]:https://github.com/j178/prek
## License

Anvil is licensed under either of

- Apache License, Version 2.0 ([LICENSE-APACHE](LICENSE-APACHE) or [https://www.apache.org/licenses/LICENSE-2.0](https://www.apache.org/licenses/LICENSE-2.0))
- MIT license ([LICENSE-MIT](LICENSE-MIT) or [https://opensource.org/licenses/MIT](https://opensource.org/licenses/MIT))

at your option.

Unless you explicitly state otherwise, any contribution intentionally submitted
for inclusion in Anvil by you, as defined in the Apache-2.0 license,
shall be dually licensed as above, without any additional terms or conditions.
