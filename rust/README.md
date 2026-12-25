# Rust task workspace

The task contract defines the messages exchanged between a host and a task
executable. The example plugin advertises `noop` and `report_vpc_count`.
A host checks the protocol version, sends batches, verifies that each result
matches the invocation at the same position, and sends a stop message when done.

Use only trusted worker executables. They run as the calling user. Reserve
standard output for protocol messages and send diagnostics to standard error.

Run these commands from the repository root with stable Rust and Clippy installed.

```sh
cargo fmt --all --check --manifest-path rust/Cargo.toml
cargo clippy --locked --workspace --all-targets --manifest-path rust/Cargo.toml
cargo test --release --locked --workspace --manifest-path rust/Cargo.toml
```

The integration tests launch the local example plugin with synthetic targets.
They require no cloud credentials. The Python CLI continues to run as before.
