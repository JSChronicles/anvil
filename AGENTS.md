# Agent Instructions

Use the external plugins configured in [Anvil's marketplace](.agents/plugins/marketplace.json)
for implementation, editing and review.

For a fresh Codex installation, run these commands from the Anvil repository root
and start a new session.

```console
codex plugin marketplace add .
codex plugin add anvil-task-builder@anvil
codex plugin add coding-best-practices@anvil
```

- Use `anvil-task-builder` from [Anvil Task Builder](https://github.com/JSChronicles/anvil-task-builder)
  for Anvil tasks, providers, workflows, CLI changes and runtime contracts.
- Use `rust-best-practices` from [Coding Best Practices](https://github.com/JSChronicles/coding-best-practices)
  for Rust code and Cargo configuration.
- Use `python-best-practices` from the same plugin for Python code.
- Combine Anvil guidance with the applicable language skills. For mixed or
  repository-wide work, use `coding-best-practices-router` to select relevant skills.
