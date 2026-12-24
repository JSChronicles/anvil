# builda-bod-workshop

Open builda-bod-workshop.html in a modern browser. Send that file to share the app. It contains the Rust WebAssembly module and needs no server. Browser storage for local files varies by browser and file location. Clearing site data can erase history. Share sends the most recent training day for the selected exercise plus its trend. The chart covers up to 30 training days, with equal spacing per day trained. The list shows the last ten sets for that lift.

The bar assumes a 45 lb bar and up to eight plates per side, with unlimited pairs of 45, 35, 25, 10, 5 and 2.5 lb plates. The drawing assumes equal-width plates. Symmetric beam deflection is scaled for visibility and limited to 16 drawing units at each tip. This illustrates load distribution and does not predict actual equipment performance.

## Rebuild from this directory

The bundled module was built with Rust 1.101.0 for wasm32-unknown-unknown. These commands select that toolchain without changing your default. Cargo 1.101 or later supports the release profile's path trimming.

    rustup toolchain install 1.101.0 --profile minimal --target wasm32-unknown-unknown
    cargo +1.101.0 test --locked
    cargo +1.101.0 build --locked --release --target wasm32-unknown-unknown
    node build.mjs
    node check.mjs

Edit preview.html and log.js for the interface and src/lib.rs for loading and bending. The Node smoke test uses simulated browser elements.
