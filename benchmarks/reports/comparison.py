"""Validate complete report artifacts outside the measured CLI process."""

import hashlib
import json
from pathlib import Path


def _normalized(data: dict) -> bytes:
    for field in ("generated_at", "rendered_at"):
        if field in data:
            data[field] = "timestamp"
    # SSO records the generation time separately for each target.
    targets = data.get("data", data)
    if isinstance(targets, dict):
        for target in targets.values():
            if (
                isinstance(target, dict)
                and "accounts" in target
                and "generated_at" in target
            ):
                target["generated_at"] = "timestamp"
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()


def _contents(path: Path) -> bytes:
    if path.suffix in {".json", ".sarif"}:
        return _normalized(json.loads(path.read_bytes()))
    if path.suffix != ".html":
        return path.read_bytes()
    page = path.read_text(encoding="utf-8")
    start = '<script id="report-data" type="application/json">'
    end = "</script>"
    if "window.__SSO_DATA__ = " in page:
        start = "window.__SSO_DATA__ = "
        end = ";</script>"
    head, data = page.split(start, 1)
    payload, tail = data.split(end, 1)
    return (
        (head + start).encode()
        + _normalized(json.loads(payload))
        + (end + tail).encode()
    )


def fingerprints(directory: Path, processor: str) -> dict[str, str]:
    """Compare templates, parsed JSON, SARIF and CSV while ignoring report clocks."""
    expected = {"audit.html"}
    if processor == "sarif_report":
        expected = {"audit.sarif"}
    elif processor == "waf_dashboard":
        expected.update({"findings.csv", "findings.json"})
    elif processor in {
        "iam_roles_report",
        "iam_users_report",
        "sso_permissions_report",
        "r53_domain_billing_report",
        "s3_storage_report",
    }:
        expected.add("audit.json")
    if {path.name for path in directory.iterdir()} != expected:
        raise ValueError(f"Unexpected output files for {processor}")
    return {
        name: hashlib.sha256(_contents(directory / name)).hexdigest()
        for name in sorted(expected)
    }
