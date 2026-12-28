#!/usr/bin/env bash
set -euo pipefail

uv run --locked --python 3.14 \
  --extra aws --extra azure --extra cloudflare --extra datadog \
  --extra gcp --extra github --extra gitlab --extra 1password \
  --extra jfrog-artifactory --extra pagerduty \
  pytest -o addopts= rust/tests -q
