# Provider Runtime And Session Lifecycle

Use this reference when creating or reviewing an Anvil provider, provider
plugin, runtime adapter, session factory, or SDK client cache.

## Provider Modes

Every new provider must define at least one explicit `provider.mode`, even when
it supports a single way to run. Choose modes from the provider's resource
model before implementing target resolution or tasks.

- For each mode, identify the configured resource, the concrete execution
  target, and whether a configuration produces one target or discovers several.
  Define how each target is identified and which resources its tasks can act on.
- Use the provider's terminology for the boundary. A parent mode can discover
  child targets, as AWS `organization` resolves to accounts. A mode can also
  target one control plane, as Artifactory `instance` targets one service URL.
- Add a separate mode when operators need a different execution boundary or
  resolution model. For example, 1Password `account` produces one account result
  and `vaults` produces one result per selected vault.

Document the required mode and its selection behavior in an example. Verify the
resolved target IDs and count, and validate that missing or unsupported modes
are rejected through normal configuration loading and provider validation.

## Ownership Boundaries

Keep ownership explicit:

- A `Provider` prepares provider-owned execution targets and creates one
  `ProviderExecutionRuntime` per active execution target.
- A runtime's `build_session(region=...)` returns the task-facing session for
  one concrete execution-target/location coordinate.
- The engine shares that session across every task planned for the coordinate.
  It removes the session from its cache after the coordinate's last task
  settles and calls `close()` when the session exposes it.
- `ProviderExecutionRuntime.close()` is the fallback for resources owned by the
  runtime itself and must handle cancellation, partial construction, and
  failures.

Do not retain the same heavyweight session or client in both the returned
session and a runtime list or cache. If a provider must retain it, ensure the
coordinate session's `close()` releases the underlying SDK resources and clears
the retained reference, or provide an equivalent bounded lifecycle.

## Target Filters

Define what target-level `include` and `exclude` select for each provider mode.
Use stable IDs or keys and document the behavior when both filters are omitted.

- **Execution targets.** Apply filters before planning tasks when each selected
  resource owns its execution context. AWS `organization` mode selects accounts
  and runs tasks only on the accounts that pass the filter.
- **Resources inside one execution target.** Keep the account, instance, or
  other control plane as the execution target. Pass the effective selection to
  every task that operates on those resources. For example, Artifactory
  `instance` mode filters by repository key. 1Password `account` mode filters
  both vault and item inventories by vault ID.

Resolve YAML and CLI filters in `resolve_target_filters()` before provider
preparation. Follow the established precedence for the mode. For explicit
allowlists, use `narrow_include()` when `--include` should only narrow the YAML
selection. Keep an empty effective allowlist distinct from an omitted one so
an empty match never falls back to discovery or all resources. Validate
conflicting filters, unsupported modes, and the handling of unknown IDs.

Use the effective selection even when a task accepts resource selectors in
`metadata`. A task selector may narrow the provider filter. Reject selectors
outside it. A discovery call may enumerate visible resources to apply an
exclusion. Keep excluded resources out of subsequent checks, mutations, and
results within that selection.

Test both YAML filters and supported CLI overrides through normal provider
execution. Cover the default selection, a narrowing that matches nothing, and
invalid filters. Assert the selected execution targets or task results and
verify that excluded resources receive no per-resource calls.

## Cleanup Contract

A task-facing session that owns any of the following should implement an
idempotent `close()` method:

- HTTP transports or connection pools;
- generated SDK clients;
- background workers or executors;
- refreshable credentials with external resources;
- per-coordinate caches containing provider response objects.

Close every owned resource even when one close operation fails. Clear caches
before raising cleanup errors so a failed close does not keep the entire object
graph reachable. Redact credentials and tokens from cleanup errors.

Runtime `close()` must release all remaining provider-owned resources and be
safe after zero, partial, or complete session construction. Do not rely on
garbage collection for network clients.

## Cache Rules

- Bound cache lifetime to the narrowest valid ownership scope: invocation,
  coordinate, execution target, or configured target.
- Add explicit eviction when the key space grows with accounts, subscriptions,
  projects, repositories, regions, or locations.
- Avoid process-wide SDK-client caches unless their maximum key space is both
  small and documented.
- A concurrency limit bounds active work; it does not bound a cache that retains
  every completed key.
- Cache compact authentication or discovery facts instead of complete SDK
  clients when either representation can satisfy later work.

## Provider Review Checklist

1. Identify who owns each credential, session, SDK client, transport, and cache.
2. Verify `build_session()` does not duplicate ownership in the runtime.
3. Verify coordinate settlement closes and dereferences heavyweight sessions.
4. Verify runtime cleanup handles cancellation and exceptions.
5. Verify discovery and session-factory caches have bounded key spaces or
   explicit eviction.
6. Test that tasks in one coordinate reuse one session.
7. Test that the session closes after the coordinate's last task and before a
   broader fan-in task runs.
8. Test that every remaining resource is closed after a task, outcome hook, or
   cleanup failure.

For large-fleet tests, assert lifecycle events rather than relying only on peak
RSS measurements. A useful regression proves that completed coordinates are no
longer strongly reachable while later targets are still executing.
