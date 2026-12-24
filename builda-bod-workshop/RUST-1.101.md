# Rust 1.101 upgrade plan

Scope this upgrade to the offline workshop. Keep the JavaScript fallback, WASM exports and saved workout format unchanged. Use the [Rust 1.101 announcement](https://blog.rust-lang.org/2026/12/24/Rust-1.101.0/) as the reference for Cargo settings and optimization hints.

## Results from 2026-12-24

All five phases completed on Windows x64 with Node 24.22.3. Rust 1.100.1 (20ddd0171, LLVM 23.1.5) and Cargo 1.100.1 (3acc79c0c) produced the original HTML exactly. Rust 1.101.0 (4fe83d837) and Cargo 1.101.0 (6b5fa4792) produced the same sizes. Cargo.lock was unchanged.

| Build | WASM SHA-256 (17,679 bytes) | HTML SHA-256 (35,623 bytes) |
| --- | --- | --- |
| 1.100.1 | 01f675f9d9462deaee53a4d373f089f36a60631eb6fce9cc4eff6f0b95810ffc | ddda124d0e69b98c3c640b8c59bc89b32579f6bb33ddc25aba9385d25f01ead1 |
| 1.101.0 | 445fe4d31346995aa6fbbde3d89d88c8506668d3052d091cdfc306fba3110e2d | e09851694a92d3ad1e042f0f62361993368a29cf751e2f07c3a4e4148ea21eb3 |

The compiler-only build, both clean builds with trimming and the final bundle matched each other. No local user or project paths were found in the trimmed modules. Retain trimming as a safeguard for future changes.

Two native tests and both Node checks passed. The smoke test now checks that WASM loaded before comparing it with the fallback. Offline headless Chrome logged a 230 lb set, restored it after reload and produced the expected share text through a test stub.

Median time in microseconds over seven batches after two warmups in headless Chrome

| Operation | Rust 1.100.1 | Rust 1.101.0 |
| --- | ---: | ---: |
| Plate plan, varying weights | 0.31 | 0.31 |
| 480 deflection calls with JS loop overhead | 1.83 | 1.80 |
| Eight-plate SVG redraw, excluding paint | 60.8 | 65.2 |

The deflection workload took about 3% of the redraw time. This single browser run does not establish a change in rendering speed. Keep size optimization without per-function hints.

## Phase 1 — Establish the 1.100.1 baseline

- [x] Work in a scratch copy of the workshop without the target directory. Save the original HTML separately because `node build.mjs` overwrites it.
- [x] Record `rustc -Vv`, `cargo -V` and `node -v`. Run the checks below with the existing 1.100.1 toolchain.
- [x] Record byte counts and SHA-256 hashes for the release WASM and generated HTML. Keep both files for comparison and rollback.

Proceed when the native tests and both Node checks pass. Investigate any existing failures before changing compilers.

## Phase 2 — Isolate the compiler upgrade

- [x] Install the toolchain alongside stable with `rustup toolchain install 1.101.0 --target wasm32-unknown-unknown`. Keep the machine-wide default unchanged.
- [x] Run the checks with `cargo +1.101.0` and the original manifest. Compare sizes against phase 1. Check any lockfile changes.
- [x] Record the tested compiler and target in README.md. Keep the existing minimum version policy unless the source starts requiring a new API.

Proceed when both exports agree with the fallback and the offline bundle passes. Compiler versions can produce different hashes.

## Phase 3 — Evaluate release path trimming

- [x] Add `trim-paths = "object"` under the existing `[profile.release]` in Cargo.toml. Keep `opt-level = "s"` and `strip = true`.
- [x] Build in two clean directories with different absolute paths using the same 1.101.0 toolchain, inputs and environment. Compare WASM and HTML hashes across directories. Inspect both raw WASM files for local paths, including the user profile and workspace roots. The HTML embeds WASM as base64.
- [x] Compare against phase 2 to identify what trimming actually changed. Record an unchanged binary if stripping already removed the paths. Investigate differences between directories before claiming reproducibility.

Keep the setting as a release safeguard if checks pass and tooling remains usable. Revert just the setting if it causes a regression.

## Phase 4 — Package and verify

- [x] Apply the verified manifest and README changes to the workshop. Run the checks again and retain the regenerated builda-bod-workshop.html if its contents changed.
- [x] Open the file offline in a browser. Change the weight, log a test set, reload and check history where local storage is supported. Verify the share text without sending it.
- [x] Review the final file list and sizes. Exclude build directories and scratch copies. Restore the saved HTML and previous manifest if the final checks fail.

## Phase 5 — Only if profiling shows a bottleneck

Benchmark repeated plate calculations and bar redraws in the browser. If WASM computation is significant, try `#[optimize(speed)]` on the measured hot function alone. Compare repeated warmed runs and bundle sizes against phase 3. Keep the hint only for a repeatable user-visible improvement that justifies any size increase. Otherwise retain the size-optimized profile.

## Checks for each build

Run from the workshop directory. For phase 1 omit `+1.101.0` on the baseline toolchain.

```sh
cargo +1.101.0 test --locked
cargo +1.101.0 build --locked --release --target wasm32-unknown-unknown
node build.mjs
node check.mjs
```

Expect both offline bundle and mobile fallback checks to pass. The fallback comparisons cover integer weights from 0 through 800 and 215 deflection samples.
