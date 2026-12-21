# Live AWS measurements for Python releases

Run **Historical AWS benchmarks** manually from Anvil's `main` branch.
The workflow uses the protected `aws-benchmarks` environment. Configure
`BENCHMARK_ROLE_ARN` for the payer OIDC role and `BENCHMARK_ACCOUNT_ID`
and `BENCHMARK_ROLE_NAME` for the dedicated member account. The existing
`BENCHMARKACCOUNTID` and `BENCHMARKROLENAME` names also work.

The runner prepares isolated Python 3.14 environments for all 28 tagged
versions from v0.30.0 through v0.45.0 using pinned commits and lockfiles.
It authenticates with OIDC and measures each version in sequence.

| Workload | Scope |
| --- | --- |
| `noop` | Session setup and dispatch across 17 regions |
| `count_vpc` | EC2 inventory across the same 17 regions |
| `get_aws_inline_policies` | IAM users, roles and groups once per account |

Each task runs once to warm up and five times for the median. Times include
CLI startup and result writes. Dry runs still read IAM policies. Keep raw
results private and inventory stable. A failed command, missing region or
change in results stops the job before artifact upload.

The benchmark harness uses psutil outside the release environments. The
JSON contains a median for each measurement across the five timed runs.

| Field | Meaning |
| --- | --- |
| `seconds` | Elapsed time including time waiting on AWS |
| `cpu_seconds` | User and system CPU time for the CLI and workers it waited for |
| `cpu_percent` | CPU seconds divided by elapsed seconds times 100. One busy core is 100%. |
| `peak_rss_mib` | Highest sampled sum of process resident memory in MiB |
| `avg_rss_mib` | Time-weighted average of that sum in MiB |

The monitor samples the CLI and its descendants roughly every 25 ms.
Short peaks can be missed and shared pages can be counted more than once.
Linux reports CPU time on process exit. Windows uses sampled CPU totals,
which may miss short-lived processes or their final interval.

After a successful run, download `aws-python-history` within 30 days.
Review the 28 JSON files and place them in `benchmarks/python/` in Ops
Foundry. Each file contains aggregate metrics, measurement date, version,
commit, region count and sample count. Dates reflect the current AWS run.
Keep simulator data separate.
