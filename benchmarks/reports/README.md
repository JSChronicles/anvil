# Local report benchmarks

Compare the Python and native Rust CLIs on identical synthetic saved runs.
Run these commands from the repository root with the project dependencies installed.
Rebuild the release binary after changing Rust code.

```sh
cargo build --release --locked --manifest-path rust/Cargo.toml
uv run python -m benchmarks.reports.run
uv run python -m benchmarks.reports.run --processor waf_dashboard --accounts 200 --runs 5
```

The default covers all ten reports with 50 synthetic accounts. Use
`--help` to list processors. The WAF fixture generates 40 load balancers,
10 distributions and 20 DNS records per account.

Each engine gets one warm-up and five measured runs by default. The order
alternates each pass. Measurements cover CLI startup, reading the saved
run and writing all report files. Fixture generation and output checks
are outside the timer.

The table shows median elapsed time, process CPU time, peak resident memory
(peak working set on Windows), and total output bytes. Very short runs can
show zero CPU time on Windows due to timer resolution. Compare runs on the
same machine. JSON formatting can affect byte counts.

Each pass must match the first Python output, including companion files.
The checks compare HTML templates, embedded data, JSON, SARIF and CSV,
ignoring report generation timestamps and JSON formatting.

Inputs use generated sample names, sequential account numbers and reserved
example domains. No cloud credentials or live inventory are needed.
Temporary inputs and reports are removed when the benchmark exits normally
or a comparison fails. After all checks pass, the runner saves measurements
and run settings in a new `metrics-*.json` file under the Git-ignored
`results/report-benchmarks/` directory. Local runs do not update release history.

## Workflow comparisons

Manual and release runs measure all ten reports on 200 synthetic accounts
with five timed runs per engine on Ubuntu. The workflow uses `--workflow-output`
to save only medians and workload metadata. Output mismatches fail the job.

The GitHub Actions summary compares each processor and engine with the latest
release using the same dataset version. The first release establishes a baseline.
An increase of at least 10% triggers a warning when it also adds at least
10 ms of wall or CPU time or 1 MiB of peak memory. Output size is informational.
Warnings do not block the release.

Increment `DATASET` in `benchmarks/reports/__init__.py` when changing the
synthetic workload, processor list or measurement method. Only releases
append report medians to `benchmarks/data/reports/`. The AWS dashboard
continues to read the existing top-level files.
