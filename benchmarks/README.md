# AWS release benchmarks

Each successful release measurement adds one file to [data/](data/) on
`main`, named `vMAJOR.MINOR.PATCH.json`. Files are append-only. The dashboard
shows the latest 30 measured versions by default and can show the full history.
There is no separate data branch, bucket or external chart service.

## What the numbers mean

The production CLI runs a single explicit AWS account in dry-run mode on
one Ubuntu 24.04 GitHub runner. The timer covers process launch through
shutdown, including authentication, SDK work and result writes. Build and
installation time are excluded. Each mode gets one warm-up and five timed
runs in rotating order. The dashboard reports median wall time in seconds.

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
3. Run **AWS benchmarks** manually on main to verify access. Manual and
   nightly runs (04:27 UTC) retain only the sanitized `aws-timings` artifact
   for 30 days. They warn on a slowdown of 10% or more versus the latest
   recorded release.
4. Give the existing downstream GitHub App access to `JSChronicles/opsfoundry`
   with Contents write permission for repository dispatch. Install the
   [Ops Foundry Pages workflow](https://github.com/JSChronicles/opsfoundry/blob/main/.github/workflows/pages.yml)
   on its default branch before enabling live measurements.

After package publication, the release workflow benchmarks the release SHA.
A separate job uses the existing release bot to commit the validated file
and sends `anvil_benchmarks_updated` to Ops Foundry, which reads the latest
history from Anvil's main branch and builds the
[performance dashboard](https://opsfoundry.dev/anvil/benchmarks/).
The history commit skips normal CI. A benchmark
failure can mark the workflow failed after publication. It does not undo a
release. If branch rules reject the bot or main advances during the push,
download the release's `aws-timings` artifact, extract `measurement.json`
and use the reviewed PR process with the matching release tag and SHA.

```sh
python -m benchmarks.history --record measurement.json --tag "$TAG" --sha "$SHA"
```

## Backfill v0.40.0 through v0.45.0

On main, manually dispatch **AWS benchmarks** and enable **backfill**.
The workflow prepares eight pinned Python-only releases, including v0.41.1
and v0.44.1, in separate Python 3.14 environments with each release's
locked dependencies. The original Python CLI runs one warm-up and five
timed trials per workload. Dates reflect measurement time.

Download the `aws-python-history` artifact and place its eight JSON files
in `benchmarks/python/` in Ops Foundry for review. Keep them out of
Anvil's three-mode regression baseline. Scheduled and release runs
continue to measure the current build.

## Reproduce the local simulator view

Use a fresh directory and a checkout with full Git history. Preparation
requires uv and access to the packages pinned in the release lockfiles.

```sh
python -m benchmarks.backfill prepare build/legacy-bench
python -m benchmarks.simulate build/legacy-bench
```

The second command runs the original Python CLIs against a loopback HTTP
fixture with dummy credentials. It checks task results and API request
counts before writing each version. Rerun it to resume a partial comparison.
Use a new output directory when changing machines or workloads.

The combined `build/legacy-bench/simulator.json` belongs in Ops Foundry at
`docs/anvil/benchmarks/simulator.json`. Keep the `source: simulator` marker.
The live history importer rejects simulator records. Update the simulator
environment description on the dashboard if the platform or Python changes.

## Verify without AWS

For a manual history merge or a failed dispatch, run **Deploy GitHub Pages**
on Ops Foundry's main branch. The site can be rebuilt without AWS credentials.

The Live AWS view stays empty until the first verified AWS measurement.
Run `uv run pytest -o addopts= tests/benchmark/test_release_history.py` for
offline checks. The older Windows and scheduler experiments in
[`rust/benchmarks`](../rust/benchmarks/) measure different workloads and
are excluded from release history.
