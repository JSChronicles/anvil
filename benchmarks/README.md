# AWS and report benchmarks

For offline Python and Rust comparisons, see [Local report benchmarks](reports/README.md).

Each successful release measurement adds two append-only files on `main`.
AWS medians go in `benchmarks/data/vMAJOR.MINOR.PATCH.json` and synthetic
report medians in `benchmarks/data/reports/vMAJOR.MINOR.PATCH.json`. The dashboard
shows the latest 30 measured versions by default and can show the full history.
There is no separate data branch, bucket or external chart service.

## What the numbers mean

The production CLI runs a single explicit AWS account in dry-run mode on
one Ubuntu 24.04 GitHub runner. The timer covers process launch through
shutdown, including authentication, SDK work and result writes. Build and
installation time are excluded. Each mode gets one warm-up and five timed
runs in rotating order. The dashboard shows independent medians for wall
time and CPU time in seconds, CPU utilization, peak RSS and average RSS.
One busy core is 100%. Every 25 ms or so the monitor sums the resident
memory of the CLI and its workers in MiB. Average RSS is time-weighted.
Shared pages can count twice and brief spikes may be missed. Linux uses
CPU accounting at exit. Windows estimates CPU totals from samples.

| Workload | Scope |
| --- | --- |
| `noop` | 17 regional sessions, no regional service calls |
| `count_vpc` | EC2 pagination in the same [17 regions](run.py) |
| `get_aws_inline_policies` | IAM users, roles and groups once per account |

Python runs the Python scheduler and tasks. Rust runs the native scheduler
and tasks. Rust + Python uses the Rust AWS provider with Python workers.
The [benchmark plugin](plugin/) exposes aliases for the original Python
functions to avoid native task selection. The runner checks provider and
task engines, task results, regions and account identity for every sample.
Keep the account inventory stable during measurement. Differences invalidate
the run. Timings can still vary with runner load and network latency.

## Deploy the AWS roles

In the AWS Organizations management (payer) account, check that the organization
has all features enabled and [StackSets trusted access](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/stacksets-orgs-activate-trusted-access.html)
is active. This is an organization-wide setting. Use one region only because
IAM roles are global.

1. Use the separately managed benchmark infrastructure template to create
   a **regular CloudFormation stack** named `anvil-benchmarks`.
2. Set `BenchmarkAccountId` to the 12-digit member account ID and
   `TargetOrganizationalUnitId` to its parent OU ID or the organization's
   root ID. Use the ID beginning with `ou-` or `r-`, not the organization ID.
3. Leave `CreateGitHubProvider=No` if the payer account already has the
   GitHub provider with audience `sts.amazonaws.com`. Choose `Yes` only
   when it is absent. Acknowledge named IAM resources and create the stack.
4. Check that StackSet `AnvilBenchmarkExecution` has one current stack
   instance in the benchmark account before enabling GitHub. The intersection
   filter limits deployment to that account. Automatic deployment is off.

The parent creates `AnvilBenchmarkOIDCRole` with trust limited to
`repo:JSChronicles/anvil:environment:aws-benchmarks`. Its only permission
is assuming the member's `AnvilBenchmarkRole`. The embedded StackSet template
grants that role read access to VPC and IAM inline policy inventory.
Use synthetic inventory because dry runs still read policy documents.
If either role exists from a previous deployment, resolve ownership before
deploying this stack. CloudFormation cannot create duplicate named roles.

## Enable on GitHub

1. Create the `aws-benchmarks` environment in Anvil and restrict deployment
   branches to `main`. See [GitHub's AWS OIDC instructions](https://docs.github.com/en/actions/how-tos/secure-your-work/security-harden-deployments/oidc-in-aws).
2. Add three environment secrets under **Settings → Environments → aws-benchmarks**
   using the parent stack outputs. Set `BENCHMARK_ROLE_ARN` to
   `BenchmarkRoleArn`, `BENCHMARK_ACCOUNT_ID` to
   `BenchmarkAccountId`, and `BENCHMARK_ROLE_NAME` to its `BenchmarkRoleName`
   (defaults to `AnvilBenchmarkRole`). GitHub authenticates the payer profile
   once. Each timed CLI invocation assumes the member role.
3. Run **AWS and report benchmarks** manually on main to verify access.
   Manual runs keep both aggregate files in the `aws-timings` artifact for
   30 days without writing history. Only releases and manual dispatches run
   these benchmarks. For AWS, a 10% increase in wall time, CPU time or either memory
   metric generates a warning. CPU utilization is informational. The
   comparison uses the latest
   recorded release.
4. Give the existing downstream GitHub App access to `JSChronicles/opsfoundry`
   with Contents write permission for repository dispatch. Install the
   [Ops Foundry Pages workflow](https://github.com/JSChronicles/opsfoundry/blob/main/.github/workflows/pages.yml)
   on its default branch before enabling live measurements.

After package publication, the release workflow benchmarks the release SHA.
The same runner benchmarks reports before AWS authentication using the
same release build. See [report comparisons](reports/README.md#workflow-comparisons)
for the workload and warning thresholds.
A separate job uses the existing release bot to commit both validated files
and sends `anvil_benchmarks_updated` to Ops Foundry, which reads the latest
history from Anvil's main branch and builds the
[performance dashboard](https://opsfoundry.dev/anvil/benchmarks/).
The history commit skips normal CI. A benchmark
failure can mark the workflow failed after publication. It does not undo a
release. If branch rules reject the bot or main advances during the push,
download the release's `aws-timings` artifact, extract `measurement.json` and `reports.json`
and use the reviewed PR process with the matching release tag and SHA.

```sh
python -m benchmarks.history --record measurement.json --reports reports.json --tag "$TAG" --sha "$SHA"
```

## Verify without AWS

To benchmark provider virtual environments, build the release binaries and set
`ANVIL_DEPENDENCY_BENCHMARK` to a new JSON file. The following opt-in test
uses a local SDK wheel and loopback AWS responses. It measures five cold
installs and five warm reuses per engine.
Each cold run has a fresh uv cache and Anvil cache. The test uses an existing
uv installation and excludes tool download time.

```sh
uv run --locked --extra aws --with psutil==7.2.2 python -m pytest -o addopts= rust/tests/test_dependency_benchmark.py
```

For a manual history merge or a failed dispatch, run **Deploy GitHub Pages**
on Ops Foundry's main branch. The site can be rebuilt without AWS credentials.

The Live AWS view stays empty until the first verified AWS measurement.
Run `uv run pytest -o addopts= tests/benchmark/test_release_history.py` for
offline checks. The older Windows and scheduler experiments in
[`rust/benchmarks`](../rust/benchmarks/) measure different workloads and
are excluded from release history.

## Local diagnostics

Use `--benchmark` with the native AWS runner to record target preparation,
task resolution, authentication, discovery and entity execution times.
Preparation includes authentication and resolution. Do not add these
overlapping phase durations. Worker utilization divides total entity seconds
by the elapsed entity window and the worker limit. Peak active coordinates
counts concurrent account and region operations. The role refresh counter
excludes initial credential loads and failed requests. See [the parity audit](parity.md).

For the local three-mode AWS comparison, set the account and role variables
as described above and select a suitable AWS profile. Run the following from
the repository root after building the release binaries. These local commands
leave the GitHub release workflow and the public history unchanged.

```sh
uv run --locked --extra aws --with ./benchmarks/plugin --with psutil==7.2.2 python -m benchmarks.run --workstation --output workstation.json
```

This uses a progress bar and diagnostics for all modes. The workstation
record is deliberately rejected by the release history validator.

To measure process-tree memory without AWS access, set `ANVIL_SCALE_OUTPUT`
to a new JSON file and run the opt-in fixture below. It uses local STS
responses, explicit accounts, 17 regions, 10 account workers and one or
four concurrent regions per account. It checks each task and engine before
reporting five samples and their median. One warm-up per mode is discarded.
It does not measure organization discovery or real AWS latency.

```sh
uv run --locked --extra aws --with ./benchmarks/plugin --with psutil==7.2.2 python -m pytest -o addopts= rust/tests/test_memory_scaling.py
```
