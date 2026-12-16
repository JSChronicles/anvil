---
name: anvil-task-builder
description: Builds and maintains Anvil tasks, providers, workflows, schemas, provider plugins and templates, and SARIF-compatible detect_ tasks across the Python and Rust engines. Use for stock and extension tasks, task scope, provider discovery or sessions, dry-run and results, native dispatch, executable task plugins, engine parity, and Anvil YAML or runner changes.
metadata:
  author: JSChronicles
  version: "0.16"
---

# Anvil Task Builder

Use this skill to create Anvil tasks and providers that satisfy their runtime
contracts, keep resource ownership bounded, behave safely in dry-run mode, and
validate through Anvil's discovery paths.

## Workflow

1. Decide whether the task is a stock task or plugin task. Stock tasks ship
   with Anvil. Python plugins use package entry points, and executable plugins
   are registered with the Rust engine.
2. Identify the affected runtime paths. A task can be a Python module run by
   either scheduler, a native Rust handler, or a standalone task executable.
3. Choose scope from the provider's resource ownership boundary. Preserve the
   task name, metadata, dependency inputs, dry-run behavior, actions, and returned
   data when implementing an existing task for another runtime.
4. Follow [the Python contract](references/runtime-contract.md) for Python
   modules and [the Rust guide](references/rust-runtime.md) for native tasks,
   executable plugins, and Rust dispatch or provider changes.
5. Add or update a YAML example when it helps explain scope, metadata, or
   dependencies. Keep the same YAML contract for equivalent implementations.
6. Validate through the applicable discovery and execution paths. Use
   `uv run anvil validate --tasks` for Python task discovery and the Rust
   guide's CLI and parity checks for Rust execution.

For provider work, first read `references/provider-runtime-lifecycle.md`. Define
at least one required provider mode, choose its execution boundary, and specify
`include` and `exclude` behavior for each mode. Validate the provider contract
and provider-specific tests in addition to normal task validation.

## Shared Rules

- Name list and mutation tasks with a singular resource noun, such as
  `list_user`, `remove_user`, `list_dns_record`, or `remove_team_member`.
- Let one singularly named task operate on one or more selected resources. Use a
  plural metadata key containing an array, such as `users: [USER_ID]`; require
  the array shape even when it contains one item. Do not add separate plural
  task variants such as `remove_users`.
- Qualify the task name when a provider has multiple resource or identity
  boundaries, such as `remove_iam_user`, `remove_idc_user`, or
  `remove_account_member`.
- Require a non-empty selector array for destructive tasks. A list task may
  treat an omitted selector array as “list all” only when that behavior is safe
  and documented.
- Treat renaming a discovered task or changing its metadata contract as a
  breaking change. Update YAML examples, documentation, and tests, and use a
  breaking Conventional Commit marker plus a `BREAKING CHANGE:` footer.
- Use the registered task name in YAML. Apply scope at the provider resource
  ownership boundary.
- Use `target` for resources independently owned by each resolved execution
  target and `configured_target` only when work belongs to the original
  configured target or its shared control plane. Split a module that combines
  resources requiring different scopes.
- Treat scope as a safety decision for destructive tasks. An account-wide or
  provider-global mutation left at default region scope can execute repeatedly
  for the same target.
- Check `dry_run` before every mutating API call.
- Prefix dry-run log and action messages with `(dry-run)` for planned work.
- Use logs for task-specific troubleshooting and recorded actions for concise
  audit-level planned or completed operations.
- Return task-specific JSON-serializable data only.
- Do not duplicate execution context already included by the engine unless the task needs a transformed value.
- Validate required `metadata` values before provider operations and report
  errors with enough context to identify the task and invalid field.
- Prefer provider SDK pagination helpers for list and describe APIs that can paginate.
- Give provider sessions and clients a clear owner and bounded lifetime. Make
  explicit cleanup idempotent when the runtime owns resources that require it.

## Python Rules

- Universal stock tasks live under `src/anvil/providers/tasks/<task_name>.py`.
  Provider-specific stock tasks live under
  `src/anvil/providers/<provider>/tasks/<task_name>.py`. Match the YAML task
  name to the module filename without the `.py` extension.
- Define a callable keyword-only `run()`. Put operator-facing details and
  required metadata in its Google-style docstring for `anvil list --tasks
  <task_name> --detail`. Include `Args:`, `Returns:`, and `Raises:` when
  applicable. Use the supplied target- and region-scoped session.
- Omit `TASK_SCOPE` only when one invocation per resolved target and location
  is correct. Otherwise declare a provider-supported scope.
- Use `actions.record(...)` for audit actions. Raise a clear `RuntimeError`
  for invalid task metadata.
- Keep task modules import-safe. Make provider SDK calls during execution.
  Import optional SDK objects inside the function that uses them. Put type-only
  SDK imports behind `TYPE_CHECKING` when postponed annotations are enabled.
- Use the package entry-point groups in
  [the Python contract](references/runtime-contract.md) for task extensions,
  provider collections, and processors. Derive the provider-specific task
  group from the provider's `ProviderMetadata.name`.
- Keep one owner for each session. Follow
  [the provider lifecycle](references/provider-runtime-lifecycle.md) for
  coordinate caches and cleanup.

## Reference Loading

Load only the reference files needed for the current task:

- For Python stock and extension tasks, package entry points, and `run()`
  signature rules, read `references/runtime-contract.md`.
- For native Rust tasks, Rust provider paths, executable task plugins, engine
  routing, and parity checks, read `references/rust-runtime.md`.
- For provider modes, target filters, and Python runtime and session ownership,
  read `references/provider-runtime-lifecycle.md`.
- For choosing, changing, documenting, or reviewing task scope, read `references/task-scopes.md`.
- For dry-run behavior, action recording, logging, and result shape, read `references/dry-run-and-actions.md`.
- For task granularity, inventory task boundaries, performance, and region concurrency, read `references/task-granularity.md`.
- For concurrency guidance specific to workflows that target only the payer/management account, read `references/payer-management-account-tasks.md`.
- For AWS read-only and mutating task implementation patterns, read `references/aws-task-patterns.md`.
- For GitHub REST task helpers, repository target rules, and metadata helpers, read `references/github-task-patterns.md`.
- For SARIF-compatible `detect_` tasks and `sarif_findings` output, read `references/sarif-detection-tasks.md`.
- For YAML examples, invocation IDs, dependencies, dependency data, and validation commands, read `references/yaml-and-validation.md`.

## Review Behavior

When reviewing Anvil tasks or providers, prioritize runtime contract violations,
incorrect scope or repeated global work, missing dry-run guards, invalid metadata,
session ownership and cleanup, and drift in results or actions. Check task
discovery or registration and coverage for the affected behavior. Check Python
`--detail` documentation where applicable. For Rust changes, verify the selected
backend and which tasks execute natively. Verify scope against the provider API's
ownership boundary even when the declared scope passes validation.

If no issues are found, say so directly and mention any commands that were not run.
