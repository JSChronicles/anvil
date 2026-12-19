# Changelog

All notable changes to this project will be documented in this file.

<!-- version list -->

## v0.45.0 (2026-12-19)

### Bug Fixes

- Consolidate and reorder AWS governance examples
  ([#171](https://github.com/JSChronicles/anvil/pull/171),
  [`cac3cd4`](https://github.com/JSChronicles/anvil/commit/cac3cd4e375fe74f24ef981b3281ebe3af56df9d))

- Iam role reporting ([#171](https://github.com/JSChronicles/anvil/pull/171),
  [`cac3cd4`](https://github.com/JSChronicles/anvil/commit/cac3cd4e375fe74f24ef981b3281ebe3af56df9d))

### Features

- Add AWS and Cloudflare audit tasks and reports
  ([#171](https://github.com/JSChronicles/anvil/pull/171),
  [`cac3cd4`](https://github.com/JSChronicles/anvil/commit/cac3cd4e375fe74f24ef981b3281ebe3af56df9d))

- **aws**: Add IAM and network cleanup tasks
  ([#171](https://github.com/JSChronicles/anvil/pull/171),
  [`cac3cd4`](https://github.com/JSChronicles/anvil/commit/cac3cd4e375fe74f24ef981b3281ebe3af56df9d))


## v0.44.1 (2026-12-13)

### Bug Fixes

- **aws**: Bound warm session memory across regions
  ([#170](https://github.com/JSChronicles/anvil/pull/170),
  [`4d8455c`](https://github.com/JSChronicles/anvil/commit/4d8455cc95c44440f6ada61b96c1ff1af08df363))

- **aws**: Close clients after fast region execution
  ([#170](https://github.com/JSChronicles/anvil/pull/170),
  [`4d8455c`](https://github.com/JSChronicles/anvil/commit/4d8455cc95c44440f6ada61b96c1ff1af08df363))

### Performance Improvements

- **aws**: Restore bounded warm session reuse
  ([#170](https://github.com/JSChronicles/anvil/pull/170),
  [`4d8455c`](https://github.com/JSChronicles/anvil/commit/4d8455cc95c44440f6ada61b96c1ff1af08df363))


## v0.44.0 (2026-12-09)

### Bug Fixes

- **jfrogartifactory**: Rename the Artifactory provider
  ([#169](https://github.com/JSChronicles/anvil/pull/169),
  [`86f826d`](https://github.com/JSChronicles/anvil/commit/86f826d221f26793a2d52325d578a953e2f9b554))

### Breaking Changes

- **jfrogartifactory**: Use jfrogartifactory instead of jfrog-artifactory in provider.name and
  provider profile tables. The jfrog-artifactory installation extra is unchanged.


## v0.43.0 (2026-12-09)

### Chores

- **skill**: Bump Anvil task builder to 0.15
  ([#168](https://github.com/JSChronicles/anvil/pull/168),
  [`5f4561b`](https://github.com/JSChronicles/anvil/commit/5f4561b6ece6b29f9da06bcab4fc0f5ea988a566))

### Documentation

- **skill**: Define provider modes and target filters
  ([#168](https://github.com/JSChronicles/anvil/pull/168),
  [`5f4561b`](https://github.com/JSChronicles/anvil/commit/5f4561b6ece6b29f9da06bcab4fc0f5ea988a566))

### Features

- **1password**: Add stock provider and vault inventory
  ([#168](https://github.com/JSChronicles/anvil/pull/168),
  [`5f4561b`](https://github.com/JSChronicles/anvil/commit/5f4561b6ece6b29f9da06bcab4fc0f5ea988a566))

- **1password**: Add vault filters and item workflows
  ([#168](https://github.com/JSChronicles/anvil/pull/168),
  [`5f4561b`](https://github.com/JSChronicles/anvil/commit/5f4561b6ece6b29f9da06bcab4fc0f5ea988a566))

- **jfrog-artifactory**: Add repository filters and inventory tasks
  ([#168](https://github.com/JSChronicles/anvil/pull/168),
  [`5f4561b`](https://github.com/JSChronicles/anvil/commit/5f4561b6ece6b29f9da06bcab4fc0f5ea988a566))

- **jfrog-artifactory**: Add stock provider and repository inventory
  ([#168](https://github.com/JSChronicles/anvil/pull/168),
  [`5f4561b`](https://github.com/JSChronicles/anvil/commit/5f4561b6ece6b29f9da06bcab4fc0f5ea988a566))


## v0.42.0 (2026-12-09)

### Features

- **config**: Discover local Anvil profile configuration
  ([#167](https://github.com/JSChronicles/anvil/pull/167),
  [`b5c8fb2`](https://github.com/JSChronicles/anvil/commit/b5c8fb24f8b229fc7e252996d2d87acd22adfe90))

### Breaking Changes

- **config**: Anvil now discovers profiles in the working directory before checking the home
  directory. Rename the previous default ~/.anvil/config.toml to ~/.anvil/anvil.toml, or set
  ANVIL_CONFIG to its path explicitly.


## v0.41.1 (2026-12-09)

### Bug Fixes

- **aws**: Preserve session hooks across workers
  ([#166](https://github.com/JSChronicles/anvil/pull/166),
  [`214b1c8`](https://github.com/JSChronicles/anvil/commit/214b1c882cbca113340e53be7490982ef140289b))

### Performance Improvements

- **aws**: Reuse warm sessions for assumed-role clients
  ([#166](https://github.com/JSChronicles/anvil/pull/166),
  [`214b1c8`](https://github.com/JSChronicles/anvil/commit/214b1c882cbca113340e53be7490982ef140289b))


## v0.41.0 (2026-12-03)

### Chores

- **aws**: Fix ty type errors and apply ruff format
  ([#165](https://github.com/JSChronicles/anvil/pull/165),
  [`f0cf0ad`](https://github.com/JSChronicles/anvil/commit/f0cf0ad1b59bedc4339f21414ad1a288eacacd29))

- **docker**: Bump astral-sh/uv from 0.13.7 to 0.13.12
  ([#163](https://github.com/JSChronicles/anvil/pull/163),
  [`b096461`](https://github.com/JSChronicles/anvil/commit/b0964615c6e000db1fa13c85762a322348568bff))

- **docker**: Bump python from 3.14-slim to 3.15-slim
  ([#157](https://github.com/JSChronicles/anvil/pull/157),
  [`920c218`](https://github.com/JSChronicles/anvil/commit/920c21897fa464658d365b9d7e0bca0f4dda9f5c))

- **github-actions**: Bump the github-actions group across 1 directory with 4 updates
  ([#160](https://github.com/JSChronicles/anvil/pull/160),
  [`48496d9`](https://github.com/JSChronicles/anvil/commit/48496d9dbda1bbc3bc6a7d2eb66e93d71d392aac))

- **uv**: Bump the uv-dependencies group across 1 directory with 7 updates
  ([#164](https://github.com/JSChronicles/anvil/pull/164),
  [`b62b1d1`](https://github.com/JSChronicles/anvil/commit/b62b1d1e4da0e34640df70e0c1f5435552d24162))

### Documentation

- **examples**: Add remove_non_org_cloudtrail example
  ([#165](https://github.com/JSChronicles/anvil/pull/165),
  [`f0cf0ad`](https://github.com/JSChronicles/anvil/commit/f0cf0ad1b59bedc4339f21414ad1a288eacacd29))

### Features

- **aws**: Add set_iam_account_alias task ([#165](https://github.com/JSChronicles/anvil/pull/165),
  [`f0cf0ad`](https://github.com/JSChronicles/anvil/commit/f0cf0ad1b59bedc4339f21414ad1a288eacacd29))

- **aws**: Add tasks to list and remove non-org CloudTrail trails
  ([#165](https://github.com/JSChronicles/anvil/pull/165),
  [`f0cf0ad`](https://github.com/JSChronicles/anvil/commit/f0cf0ad1b59bedc4339f21414ad1a288eacacd29))

- **aws**: Support version comparison and exclusion rules for Lambda runtimes
  ([#165](https://github.com/JSChronicles/anvil/pull/165),
  [`f0cf0ad`](https://github.com/JSChronicles/anvil/commit/f0cf0ad1b59bedc4339f21414ad1a288eacacd29))

- **processors**: Add non-org CloudTrail HTML report
  ([#165](https://github.com/JSChronicles/anvil/pull/165),
  [`f0cf0ad`](https://github.com/JSChronicles/anvil/commit/f0cf0ad1b59bedc4339f21414ad1a288eacacd29))


## v0.40.0 (2026-12-03)

### Chores

- **tooling**: Migrate hooks to pyproject ([#162](https://github.com/JSChronicles/anvil/pull/162),
  [`226cafb`](https://github.com/JSChronicles/anvil/commit/226cafb18c39089c8614755d5ae565e947fdef2b))

- **types**: Fix ty diagnostics ([#162](https://github.com/JSChronicles/anvil/pull/162),
  [`226cafb`](https://github.com/JSChronicles/anvil/commit/226cafb18c39089c8614755d5ae565e947fdef2b))

### Features

- **aws**: Configure assume-role sessions ([#162](https://github.com/JSChronicles/anvil/pull/162),
  [`226cafb`](https://github.com/JSChronicles/anvil/commit/226cafb18c39089c8614755d5ae565e947fdef2b))


## v0.39.1 (2026-11-29)

### Bug Fixes

- **aws**: Close temporary STS clients ([#156](https://github.com/JSChronicles/anvil/pull/156),
  [`00d224f`](https://github.com/JSChronicles/anvil/commit/00d224fbf56302e89f6cd3fd4a874aa91e2717f7))

- **azure**: Close provider SDK resources ([#156](https://github.com/JSChronicles/anvil/pull/156),
  [`00d224f`](https://github.com/JSChronicles/anvil/commit/00d224fbf56302e89f6cd3fd4a874aa91e2717f7))

- **datadog**: Make session cleanup idempotent
  ([#156](https://github.com/JSChronicles/anvil/pull/156),
  [`00d224f`](https://github.com/JSChronicles/anvil/commit/00d224fbf56302e89f6cd3fd4a874aa91e2717f7))

- **gcp**: Close temporary SDK clients ([#156](https://github.com/JSChronicles/anvil/pull/156),
  [`00d224f`](https://github.com/JSChronicles/anvil/commit/00d224fbf56302e89f6cd3fd4a874aa91e2717f7))

- **github**: Close shared installation clients
  ([#156](https://github.com/JSChronicles/anvil/pull/156),
  [`00d224f`](https://github.com/JSChronicles/anvil/commit/00d224fbf56302e89f6cd3fd4a874aa91e2717f7))

- **github**: Close temporary discovery clients
  ([#156](https://github.com/JSChronicles/anvil/pull/156),
  [`00d224f`](https://github.com/JSChronicles/anvil/commit/00d224fbf56302e89f6cd3fd4a874aa91e2717f7))

- **gitlab**: Close coordinate sessions promptly
  ([#156](https://github.com/JSChronicles/anvil/pull/156),
  [`00d224f`](https://github.com/JSChronicles/anvil/commit/00d224fbf56302e89f6cd3fd4a874aa91e2717f7))

- **pagerduty**: Make session cleanup idempotent
  ([#156](https://github.com/JSChronicles/anvil/pull/156),
  [`00d224f`](https://github.com/JSChronicles/anvil/commit/00d224fbf56302e89f6cd3fd4a874aa91e2717f7))

### Build System

- Lock Python 3.14 and 3.15 ([#156](https://github.com/JSChronicles/anvil/pull/156),
  [`00d224f`](https://github.com/JSChronicles/anvil/commit/00d224fbf56302e89f6cd3fd4a874aa91e2717f7))

- Support Python 3.15 ([#156](https://github.com/JSChronicles/anvil/pull/156),
  [`00d224f`](https://github.com/JSChronicles/anvil/commit/00d224fbf56302e89f6cd3fd4a874aa91e2717f7))

### Continuous Integration

- Build ARM64 containers natively ([#156](https://github.com/JSChronicles/anvil/pull/156),
  [`00d224f`](https://github.com/JSChronicles/anvil/commit/00d224fbf56302e89f6cd3fd4a874aa91e2717f7))

- Document Python setup timing trial ([#156](https://github.com/JSChronicles/anvil/pull/156),
  [`00d224f`](https://github.com/JSChronicles/anvil/commit/00d224fbf56302e89f6cd3fd4a874aa91e2717f7))

- Restore stable pytest status check ([#156](https://github.com/JSChronicles/anvil/pull/156),
  [`00d224f`](https://github.com/JSChronicles/anvil/commit/00d224fbf56302e89f6cd3fd4a874aa91e2717f7))

- Run Ruff on hosted runner ([#156](https://github.com/JSChronicles/anvil/pull/156),
  [`00d224f`](https://github.com/JSChronicles/anvil/commit/00d224fbf56302e89f6cd3fd4a874aa91e2717f7))

- Test supported Pythons across platforms ([#156](https://github.com/JSChronicles/anvil/pull/156),
  [`00d224f`](https://github.com/JSChronicles/anvil/commit/00d224fbf56302e89f6cd3fd4a874aa91e2717f7))


## v0.39.0 (2026-11-23)

### Bug Fixes

- **runner**: Evict settled provider sessions
  ([#155](https://github.com/JSChronicles/anvil/pull/155),
  [`28a8251`](https://github.com/JSChronicles/anvil/commit/28a8251940ca20be71d8224e2c023a7ff88cb9f2))

### Documentation

- **providers**: Clarify session lifecycle ownership
  ([#155](https://github.com/JSChronicles/anvil/pull/155),
  [`28a8251`](https://github.com/JSChronicles/anvil/commit/28a8251940ca20be71d8224e2c023a7ff88cb9f2))

### Features

- **aws**: Use Operations alternate contact for inactive account owner
  ([#155](https://github.com/JSChronicles/anvil/pull/155),
  [`28a8251`](https://github.com/JSChronicles/anvil/commit/28a8251940ca20be71d8224e2c023a7ff88cb9f2))

- **processors**: Add inactive account report
  ([#155](https://github.com/JSChronicles/anvil/pull/155),
  [`28a8251`](https://github.com/JSChronicles/anvil/commit/28a8251940ca20be71d8224e2c023a7ff88cb9f2))

### Refactoring

- **processors**: Template html_report ([#155](https://github.com/JSChronicles/anvil/pull/155),
  [`28a8251`](https://github.com/JSChronicles/anvil/commit/28a8251940ca20be71d8224e2c023a7ff88cb9f2))


## v0.38.1 (2026-11-16)

### Bug Fixes

- **tasks**: Keep AWS task validation SDK-independent
  ([#154](https://github.com/JSChronicles/anvil/pull/154),
  [`8531361`](https://github.com/JSChronicles/anvil/commit/853136110146e808a3c47111baf5d6e969de9980))

### Documentation

- **skill**: Document optional SDK import safety
  ([#154](https://github.com/JSChronicles/anvil/pull/154),
  [`8531361`](https://github.com/JSChronicles/anvil/commit/853136110146e808a3c47111baf5d6e969de9980))


## v0.38.0 (2026-11-16)

### Features

- **packaging**: Make AWS dependencies optional
  ([#153](https://github.com/JSChronicles/anvil/pull/153),
  [`0846ea6`](https://github.com/JSChronicles/anvil/commit/0846ea612b1881b27970a8f505f0a3f87e5e6e46))


## v0.37.0 (2026-11-14)

### Chores

- Update versions ([#149](https://github.com/JSChronicles/anvil/pull/149),
  [`5356866`](https://github.com/JSChronicles/anvil/commit/5356866ba5745d8983bf2e4bcd9d945754240daf))

### Features

- **cli**: Show dry-run state in progress table
  ([#149](https://github.com/JSChronicles/anvil/pull/149),
  [`5356866`](https://github.com/JSChronicles/anvil/commit/5356866ba5745d8983bf2e4bcd9d945754240daf))


## v0.36.1 (2026-11-06)

### Bug Fixes

- **deps**: Update Rich ([#148](https://github.com/JSChronicles/anvil/pull/148),
  [`13e0111`](https://github.com/JSChronicles/anvil/commit/13e0111bfd8f9681f8d2aa4708670c943895b676))


## v0.36.0 (2026-11-06)

### Chores

- **actions**: Lock workflow dependencies ([#145](https://github.com/JSChronicles/anvil/pull/145),
  [`7b93d58`](https://github.com/JSChronicles/anvil/commit/7b93d584f340d2568a61ca56e9c1def04fcf65d1))

- **ci**: Pin Python job containers by digest
  ([#145](https://github.com/JSChronicles/anvil/pull/145),
  [`7b93d58`](https://github.com/JSChronicles/anvil/commit/7b93d584f340d2568a61ca56e9c1def04fcf65d1))

- **dependabot**: Run dependency updates monthly
  ([#145](https://github.com/JSChronicles/anvil/pull/145),
  [`7b93d58`](https://github.com/JSChronicles/anvil/commit/7b93d584f340d2568a61ca56e9c1def04fcf65d1))

- **docker**: Bump astral-sh/uv from 0.13.4 to 0.13.7
  ([#141](https://github.com/JSChronicles/anvil/pull/141),
  [`f4b4f05`](https://github.com/JSChronicles/anvil/commit/f4b4f053a17e0aef0086f60b9087e2307c59f2fe))

- **github-actions**: Bump the github-actions group across 1 directory with 4 updates
  ([#143](https://github.com/JSChronicles/anvil/pull/143),
  [`e02dd13`](https://github.com/JSChronicles/anvil/commit/e02dd13b16b8d60adae60dac3132dbbe00b5cd56))

- **pre-commit**: Bump the pre-commit group across 1 directory with 2 updates
  ([#137](https://github.com/JSChronicles/anvil/pull/137),
  [`7785d2d`](https://github.com/JSChronicles/anvil/commit/7785d2d252ab2b3cc0a05875d45cd02befbe8d62))

- **uv**: Bump certifi from 2026.10.18 to 2026.10.23
  ([#139](https://github.com/JSChronicles/anvil/pull/139),
  [`a1cf5c9`](https://github.com/JSChronicles/anvil/commit/a1cf5c937ca6d060443a1829994d4c8a4f4988ed))

- **uv**: Bump certifi from 2026.2.25 to 2026.10.18
  ([#138](https://github.com/JSChronicles/anvil/pull/138),
  [`61b237b`](https://github.com/JSChronicles/anvil/commit/61b237b2a1b13112c17f076e9346f9c5da8cd729))

- **uv**: Bump opentelemetry-api from 1.42.1 to 1.45.1
  ([#133](https://github.com/JSChronicles/anvil/pull/133),
  [`8c0c073`](https://github.com/JSChronicles/anvil/commit/8c0c0739926ba2e239ddbdec8cb4aca3caf64b4f))

- **uv**: Bump pyasn1 from 0.6.4 to 0.6.5 ([#144](https://github.com/JSChronicles/anvil/pull/144),
  [`3669012`](https://github.com/JSChronicles/anvil/commit/366901280846172a88c48a21065ae957168835d8))

- **uv**: Bump the uv-dependencies group across 1 directory with 12 updates
  ([#142](https://github.com/JSChronicles/anvil/pull/142),
  [`08bddd7`](https://github.com/JSChronicles/anvil/commit/08bddd7a3d5a817097f219bc8fcc9b3d8f8321d1))

### Documentation

- **cli**: Document interactive progress controls
  ([#145](https://github.com/JSChronicles/anvil/pull/145),
  [`7b93d58`](https://github.com/JSChronicles/anvil/commit/7b93d584f340d2568a61ca56e9c1def04fcf65d1))

### Features

- **cli**: Render live provider progress table
  ([#145](https://github.com/JSChronicles/anvil/pull/145),
  [`7b93d58`](https://github.com/JSChronicles/anvil/commit/7b93d584f340d2568a61ca56e9c1def04fcf65d1))

- **cli**: Render queued progress state ([#145](https://github.com/JSChronicles/anvil/pull/145),
  [`7b93d58`](https://github.com/JSChronicles/anvil/commit/7b93d584f340d2568a61ca56e9c1def04fcf65d1))

- **runner**: Emit provider target progress events
  ([#145](https://github.com/JSChronicles/anvil/pull/145),
  [`7b93d58`](https://github.com/JSChronicles/anvil/commit/7b93d584f340d2568a61ca56e9c1def04fcf65d1))

- **runner**: Report queued provider targets
  ([#145](https://github.com/JSChronicles/anvil/pull/145),
  [`7b93d58`](https://github.com/JSChronicles/anvil/commit/7b93d584f340d2568a61ca56e9c1def04fcf65d1))


## v0.35.1 (2026-10-21)

### Bug Fixes

- Update uv_build ([#132](https://github.com/JSChronicles/anvil/pull/132),
  [`75ef76c`](https://github.com/JSChronicles/anvil/commit/75ef76cc1188c308fac05a80ef9de0b770768ccf))

### Chores

- **docker**: Bump astral-sh/uv from 0.12.18 to 0.12.23
  ([#120](https://github.com/JSChronicles/anvil/pull/120),
  [`fdc8e0d`](https://github.com/JSChronicles/anvil/commit/fdc8e0dfb361d4a4b7ae78c7581458fd52639ed6))

- **docker**: Bump astral-sh/uv from 0.12.23 to 0.13.4
  ([#128](https://github.com/JSChronicles/anvil/pull/128),
  [`fa71947`](https://github.com/JSChronicles/anvil/commit/fa719478313dd6427d69bb11467847dd2ff25cfe))

- **docker**: Bump python from `51dafde` to `a2b82f3`
  ([#123](https://github.com/JSChronicles/anvil/pull/123),
  [`e8b75b3`](https://github.com/JSChronicles/anvil/commit/e8b75b3e7c49160817e6baff5c11c7bd775d0711))

- **docker**: Bump python from `caaf356` to `51dafde`
  ([#112](https://github.com/JSChronicles/anvil/pull/112),
  [`d266b22`](https://github.com/JSChronicles/anvil/commit/d266b22bc4e29967af7b6e660aaf1489567fa8c1))

- **github-actions**: Bump the github-actions group across 1 directory with 3 updates
  ([#115](https://github.com/JSChronicles/anvil/pull/115),
  [`eee054e`](https://github.com/JSChronicles/anvil/commit/eee054e44182a72219b04ef9af67236240d92de6))

- **github-actions**: Bump the github-actions group across 1 directory with 6 updates
  ([#129](https://github.com/JSChronicles/anvil/pull/129),
  [`053bda8`](https://github.com/JSChronicles/anvil/commit/053bda897db4cb65545ebd7fdf056add8fb811d3))

- **pre-commit**: Bump the pre-commit group across 1 directory with 2 updates
  ([#116](https://github.com/JSChronicles/anvil/pull/116),
  [`30d3dc3`](https://github.com/JSChronicles/anvil/commit/30d3dc32b64a72c128477839e08e19caeed6fa77))

- **pre-commit**: Bump the pre-commit group with 2 updates
  ([#124](https://github.com/JSChronicles/anvil/pull/124),
  [`1d059fb`](https://github.com/JSChronicles/anvil/commit/1d059fb7bf26c55b4ffbe0f46ce41bd78dba8246))

- **uv**: Bump oauthlib from 3.3.1 to 4.0.0 ([#122](https://github.com/JSChronicles/anvil/pull/122),
  [`5e612a3`](https://github.com/JSChronicles/anvil/commit/5e612a33983971899d503ff82b9748a3196b4b48))

- **uv**: Bump pyjwt from 2.13.0 to 2.15.0 ([#118](https://github.com/JSChronicles/anvil/pull/118),
  [`5361b8f`](https://github.com/JSChronicles/anvil/commit/5361b8f1857c380196001b4b3f055239ea51471a))

- **uv**: Bump the uv-dependencies group across 1 directory with 19 updates
  ([#130](https://github.com/JSChronicles/anvil/pull/130),
  [`5f5f39f`](https://github.com/JSChronicles/anvil/commit/5f5f39f230316736e4020d08d4e8e9ee951c39c8))

- **uv**: Bump the uv-dependencies group across 1 directory with 7 updates
  ([#119](https://github.com/JSChronicles/anvil/pull/119),
  [`a111eaf`](https://github.com/JSChronicles/anvil/commit/a111eafd784aaa0b80fa77a59b356ad494537cdd))

- **uv**: Bump the uv-dependencies group with 9 updates
  ([#121](https://github.com/JSChronicles/anvil/pull/121),
  [`5d8e9a6`](https://github.com/JSChronicles/anvil/commit/5d8e9a6d688b856aeeb84ed52fcd0ee11d4b5bf6))

- **uv**: Bump urllib3 from 2.7.0 to 2.8.0 ([#117](https://github.com/JSChronicles/anvil/pull/117),
  [`0551758`](https://github.com/JSChronicles/anvil/commit/05517587a5b4afb32dbe80bf9cdae3804773e208))


## v0.35.0 (2026-09-23)

### Chores

- **docker**: Bump astral-sh/uv from 0.12.11 to 0.12.15
  ([#99](https://github.com/JSChronicles/anvil/pull/99),
  [`2c6bdde`](https://github.com/JSChronicles/anvil/commit/2c6bdde9328fbd60ee2f3a21b20c025f3727756d))

- **docker**: Bump astral-sh/uv from 0.12.15 to 0.12.18
  ([#107](https://github.com/JSChronicles/anvil/pull/107),
  [`d6f06f5`](https://github.com/JSChronicles/anvil/commit/d6f06f5a451b49ca98a277d0b34370087dd3c7da))

- **docker**: Bump python from `cad9a2c` to `caaf356`
  ([#106](https://github.com/JSChronicles/anvil/pull/106),
  [`6836a1d`](https://github.com/JSChronicles/anvil/commit/6836a1d704d1345dc7660cacbb37b98feb287878))

- **github-actions**: Bump the github-actions group across 1 directory with 3 updates
  ([#105](https://github.com/JSChronicles/anvil/pull/105),
  [`3d545b4`](https://github.com/JSChronicles/anvil/commit/3d545b4ff0283883dea6591e5504bb818e713ff1))

- **github-actions**: Bump the github-actions group with 2 updates
  ([#101](https://github.com/JSChronicles/anvil/pull/101),
  [`ef3c8d0`](https://github.com/JSChronicles/anvil/commit/ef3c8d0aadd247c410418637c9ed6b2cbc150e43))

- **github-actions**: Bump the github-actions group with 3 updates
  ([#109](https://github.com/JSChronicles/anvil/pull/109),
  [`23ee7d8`](https://github.com/JSChronicles/anvil/commit/23ee7d8a57c9b83c2d6acc3f2c7f04c98f6d68f8))

- **pre-commit**: Bump the pre-commit group with 2 updates
  ([#110](https://github.com/JSChronicles/anvil/pull/110),
  [`7405168`](https://github.com/JSChronicles/anvil/commit/740516814b50ad7d28ae51d344cee8dac55b7816))

- **pre-commit**: Bump the pre-commit group with 2 updates
  ([#102](https://github.com/JSChronicles/anvil/pull/102),
  [`3b5c728`](https://github.com/JSChronicles/anvil/commit/3b5c728c15287e3fc8e9fc3b748e78183d6aa257))

- **uv**: Bump the uv-dependencies group across 1 directory with 4 updates
  ([#104](https://github.com/JSChronicles/anvil/pull/104),
  [`87561d9`](https://github.com/JSChronicles/anvil/commit/87561d9f411b47a13269be2d201b70e424329ba0))

- **uv**: Bump the uv-dependencies group with 11 updates
  ([#100](https://github.com/JSChronicles/anvil/pull/100),
  [`1c5d5c0`](https://github.com/JSChronicles/anvil/commit/1c5d5c0f56f389a59c018949b5977232e786e142))

- **uv**: Bump the uv-dependencies group with 4 updates
  ([#108](https://github.com/JSChronicles/anvil/pull/108),
  [`ffc6dc6`](https://github.com/JSChronicles/anvil/commit/ffc6dc670bda97dbd119dec26264b54ea363b22f))

### Features

- **aws**: Add iam role task
  ([`d7dc6eb`](https://github.com/JSChronicles/anvil/commit/d7dc6eb42b97519aaf53dbcf9ac01702f14e0ca6))


## v0.34.0 (2026-09-18)

### Continuous Integration

- Use downstream bot for promotion ([#103](https://github.com/JSChronicles/anvil/pull/103),
  [`1a11ed7`](https://github.com/JSChronicles/anvil/commit/1a11ed7c4dfabea7e18802f6f80b3009fadcf8a0))

### Features

- **ci**: Promote releases to downstream repos
  ([#103](https://github.com/JSChronicles/anvil/pull/103),
  [`1a11ed7`](https://github.com/JSChronicles/anvil/commit/1a11ed7c4dfabea7e18802f6f80b3009fadcf8a0))


## v0.33.4 (2026-09-15)

### Bug Fixes

- **build**: Exempt uv-build from package cutoff
  ([#98](https://github.com/JSChronicles/anvil/pull/98),
  [`c89868a`](https://github.com/JSChronicles/anvil/commit/c89868aba5de0ae3d42453f0951a36ebeb0134e8))


## v0.33.3 (2026-09-15)

### Bug Fixes

- Correct AWS task scopes and inventory behavior
  ([#95](https://github.com/JSChronicles/anvil/pull/95),
  [`b97028d`](https://github.com/JSChronicles/anvil/commit/b97028df228b6b27eaec95f22840f4c8d021b9da))

- Correct AWS task scopes and inventory behavior
  ([#84](https://github.com/JSChronicles/anvil/pull/84),
  [`afe3009`](https://github.com/JSChronicles/anvil/commit/afe3009cde3608ad85d0e01f4a24172fce0b8102))

- Correct AWS task scopes and inventory behavior
  ([`12a6f10`](https://github.com/JSChronicles/anvil/commit/12a6f104688a9dec3f627418b75fa1b9083564f2))

- **deps**: Update minimum dependency versions
  ([#96](https://github.com/JSChronicles/anvil/pull/96),
  [`bc19659`](https://github.com/JSChronicles/anvil/commit/bc19659c0c4867dc352655504fc8e9872914f913))

- **release**: Restore semantic release workflow
  ([#97](https://github.com/JSChronicles/anvil/pull/97),
  [`ecd7523`](https://github.com/JSChronicles/anvil/commit/ecd752391b4554089177b155fbced12450eea455))

- **runner**: Continue closing runtimes after cleanup failures
  ([#95](https://github.com/JSChronicles/anvil/pull/95),
  [`b97028d`](https://github.com/JSChronicles/anvil/commit/b97028df228b6b27eaec95f22840f4c8d021b9da))

### Chores

- **docker**: Bump astral-sh/uv from 0.12.5 to 0.12.9
  ([#86](https://github.com/JSChronicles/anvil/pull/86),
  [`058954f`](https://github.com/JSChronicles/anvil/commit/058954fd83583933ca6b3fcbfcefaa7580c94544))

- **docker**: Bump astral-sh/uv from 0.12.9 to 0.12.11
  ([#91](https://github.com/JSChronicles/anvil/pull/91),
  [`60fe524`](https://github.com/JSChronicles/anvil/commit/60fe5247c51c030666187b2292fca9045e06ca5c))

- **docker**: Bump python from `ce40764` to `cad9a2c`
  ([#85](https://github.com/JSChronicles/anvil/pull/85),
  [`3d8159d`](https://github.com/JSChronicles/anvil/commit/3d8159d33ff02265c6d4da2483f104aedab6ebb0))

- **github-actions**: Bump docker/setup-qemu-action
  ([#93](https://github.com/JSChronicles/anvil/pull/93),
  [`33d97d7`](https://github.com/JSChronicles/anvil/commit/33d97d7ee3e8bd4f3ec18592799303669d79a358))

- **github-actions**: Bump the github-actions group with 2 updates
  ([#88](https://github.com/JSChronicles/anvil/pull/88),
  [`adeb470`](https://github.com/JSChronicles/anvil/commit/adeb470680b2ca5230b47854a40b4dfae90ad6f8))

- **pre-commit**: Bump the pre-commit group with 2 updates
  ([#94](https://github.com/JSChronicles/anvil/pull/94),
  [`96cd911`](https://github.com/JSChronicles/anvil/commit/96cd9118740c624b02e8687436d7e512bc4b548d))

- **pre-commit**: Bump the pre-commit group with 2 updates
  ([#89](https://github.com/JSChronicles/anvil/pull/89),
  [`28576ac`](https://github.com/JSChronicles/anvil/commit/28576acdb25bcb316da0a0eedac2abd61e94fa82))

- **uv**: Bump httpx2 from 2.10.0 to 2.12.0 ([#90](https://github.com/JSChronicles/anvil/pull/90),
  [`b772327`](https://github.com/JSChronicles/anvil/commit/b7723271aef504f73fb85dcd86a2e3c978578201))

- **uv**: Bump the uv-dependencies group across 1 directory with 10 updates
  ([#87](https://github.com/JSChronicles/anvil/pull/87),
  [`4725d22`](https://github.com/JSChronicles/anvil/commit/4725d222e47c8943b2b92d4c0ec25a77fa58dbdd))

- **uv**: Bump the uv-dependencies group with 4 updates
  ([#92](https://github.com/JSChronicles/anvil/pull/92),
  [`71487ab`](https://github.com/JSChronicles/anvil/commit/71487abdeb0289f25de1c4cc6cb992a17990d99a))

### Continuous Integration

- **publish**: Smoke test built wheel before publishing
  ([#95](https://github.com/JSChronicles/anvil/pull/95),
  [`b97028d`](https://github.com/JSChronicles/anvil/commit/b97028df228b6b27eaec95f22840f4c8d021b9da))

### Documentation

- **skill**: Improve Anvil task scope guidance
  ([#84](https://github.com/JSChronicles/anvil/pull/84),
  [`afe3009`](https://github.com/JSChronicles/anvil/commit/afe3009cde3608ad85d0e01f4a24172fce0b8102))

### Performance Improvements

- **container**: Add BuildKit caching for platform builds
  ([`608461e`](https://github.com/JSChronicles/anvil/commit/608461ec7da3bcbfec6f3304be3b1e7a9cf93b17))

### Refactoring

- Centralize filename and task metadata validation
  ([#95](https://github.com/JSChronicles/anvil/pull/95),
  [`b97028d`](https://github.com/JSChronicles/anvil/commit/b97028df228b6b27eaec95f22840f4c8d021b9da))

- Centralize filename and task metadata validation
  ([#84](https://github.com/JSChronicles/anvil/pull/84),
  [`afe3009`](https://github.com/JSChronicles/anvil/commit/afe3009cde3608ad85d0e01f4a24172fce0b8102))

- Centralize filename and task metadata validation
  ([`eb87996`](https://github.com/JSChronicles/anvil/commit/eb87996ef0c34bb35d30bb5aff36e0ce820af6bf))

- Consolidate single-flight caching ([#84](https://github.com/JSChronicles/anvil/pull/84),
  [`afe3009`](https://github.com/JSChronicles/anvil/commit/afe3009cde3608ad85d0e01f4a24172fce0b8102))


## v0.33.2 (2026-08-25)

### Performance Improvements

- **docker**: Improve dependency caching and build efficiency
  ([`b9622d9`](https://github.com/JSChronicles/anvil/commit/b9622d95d23872790ca4fe737e17e8adaafa1cfd))


## v0.33.1 (2026-08-25)

### Bug Fixes

- **container**: Annotate multi-arch image index
  ([#82](https://github.com/JSChronicles/anvil/pull/82),
  [`24832e1`](https://github.com/JSChronicles/anvil/commit/24832e1d7848df7704586ff4acc4dc59fc89a978))

### Chores

- **docker**: Bump astral-sh/uv from 0.10.0 to 0.12.5
  ([#79](https://github.com/JSChronicles/anvil/pull/79),
  [`0983f52`](https://github.com/JSChronicles/anvil/commit/0983f522bb9db3fd17eac00760a898901327aa3a))

- **github-actions**: Bump the github-actions group with 3 updates
  ([#81](https://github.com/JSChronicles/anvil/pull/81),
  [`515a7d1`](https://github.com/JSChronicles/anvil/commit/515a7d164465fa4bba8462891e93479331ba978c))

- **pre-commit**: Bump the pre-commit group with 2 updates
  ([#78](https://github.com/JSChronicles/anvil/pull/78),
  [`f28d65b`](https://github.com/JSChronicles/anvil/commit/f28d65b32e896007ed3815c659f081f7c344545e))

- **uv**: Bump the uv-dependencies group with 7 updates
  ([#80](https://github.com/JSChronicles/anvil/pull/80),
  [`c1a8ab2`](https://github.com/JSChronicles/anvil/commit/c1a8ab219321566b67f96d0498a0ff8ec03eccd5))


## v0.33.0 (2026-08-25)

### Features

- **container**: Add official multi-platform image
  ([#77](https://github.com/JSChronicles/anvil/pull/77),
  [`50572f0`](https://github.com/JSChronicles/anvil/commit/50572f0ce981a891366b633eb9c82ac28027ddb6))


## v0.32.0 (2026-08-25)

### Bug Fixes

- **cli**: Quiet httpx/pydantic noise from Cloudflare SDK
  ([#76](https://github.com/JSChronicles/anvil/pull/76),
  [`d3c4d69`](https://github.com/JSChronicles/anvil/commit/d3c4d69a183805eb038b4285fded45d5d2ca273d))

- **security**: Key secret fingerprints with process-local HMAC
  ([#76](https://github.com/JSChronicles/anvil/pull/76),
  [`d3c4d69`](https://github.com/JSChronicles/anvil/commit/d3c4d69a183805eb038b4285fded45d5d2ca273d))

### Chores

- **github-actions**: Bump astral-sh/setup-uv ([#74](https://github.com/JSChronicles/anvil/pull/74),
  [`eec398f`](https://github.com/JSChronicles/anvil/commit/eec398f3a66203b0069dabe3d3bc489a6d3addd8))

- **github-actions**: Bump the github-actions group with 2 updates
  ([#71](https://github.com/JSChronicles/anvil/pull/71),
  [`c79075c`](https://github.com/JSChronicles/anvil/commit/c79075c127dc9220acf245c6e42b0338b7a7badf))

- **pre-commit**: Bump the pre-commit group with 2 updates
  ([#75](https://github.com/JSChronicles/anvil/pull/75),
  [`62ee555`](https://github.com/JSChronicles/anvil/commit/62ee555415f0ec74fa74e3dbab50bdce8e2c250b))

- **pre-commit**: Bump the pre-commit group with 2 updates
  ([#72](https://github.com/JSChronicles/anvil/pull/72),
  [`a2c776c`](https://github.com/JSChronicles/anvil/commit/a2c776c93c6103c08b47db56d244cc075d70a05e))

- **uv**: Bump boto3 in the uv-dependencies group
  ([#70](https://github.com/JSChronicles/anvil/pull/70),
  [`283daa9`](https://github.com/JSChronicles/anvil/commit/283daa9303e1f1fd2c72b5a753472c6cdab0c119))

- **uv**: Bump cryptography from 49.0.0 to 50.0.0
  ([#69](https://github.com/JSChronicles/anvil/pull/69),
  [`a31ea66`](https://github.com/JSChronicles/anvil/commit/a31ea666ffd4726e380c7137a1d5956f0cd4dae9))

- **uv**: Bump the uv-dependencies group with 9 updates
  ([#73](https://github.com/JSChronicles/anvil/pull/73),
  [`8149ad9`](https://github.com/JSChronicles/anvil/commit/8149ad9b4ff62978ce712fa5159bd41056193be1))

### Documentation

- Link README to Anvil documentation ([#76](https://github.com/JSChronicles/anvil/pull/76),
  [`d3c4d69`](https://github.com/JSChronicles/anvil/commit/d3c4d69a183805eb038b4285fded45d5d2ca273d))

- **examples**: Add configuration examples for new providers
  ([#76](https://github.com/JSChronicles/anvil/pull/76),
  [`d3c4d69`](https://github.com/JSChronicles/anvil/commit/d3c4d69a183805eb038b4285fded45d5d2ca273d))

### Features

- **auth**: Add generic Anvil provider profiles
  ([#76](https://github.com/JSChronicles/anvil/pull/76),
  [`d3c4d69`](https://github.com/JSChronicles/anvil/commit/d3c4d69a183805eb038b4285fded45d5d2ca273d))

- **cli**: Add root-level --version flag ([#76](https://github.com/JSChronicles/anvil/pull/76),
  [`d3c4d69`](https://github.com/JSChronicles/anvil/commit/d3c4d69a183805eb038b4285fded45d5d2ca273d))

- **cloudflare**: Add first-class Cloudflare provider
  ([#76](https://github.com/JSChronicles/anvil/pull/76),
  [`d3c4d69`](https://github.com/JSChronicles/anvil/commit/d3c4d69a183805eb038b4285fded45d5d2ca273d))

- **datadog**: Add first-class Datadog provider
  ([#76](https://github.com/JSChronicles/anvil/pull/76),
  [`d3c4d69`](https://github.com/JSChronicles/anvil/commit/d3c4d69a183805eb038b4285fded45d5d2ca273d))

- **gitlab**: Add first-class GitLab provider ([#76](https://github.com/JSChronicles/anvil/pull/76),
  [`d3c4d69`](https://github.com/JSChronicles/anvil/commit/d3c4d69a183805eb038b4285fded45d5d2ca273d))

- **packaging**: Add all optional dependency extra
  ([#76](https://github.com/JSChronicles/anvil/pull/76),
  [`d3c4d69`](https://github.com/JSChronicles/anvil/commit/d3c4d69a183805eb038b4285fded45d5d2ca273d))

- **pagerduty**: Add first-class PagerDuty provider
  ([#76](https://github.com/JSChronicles/anvil/pull/76),
  [`d3c4d69`](https://github.com/JSChronicles/anvil/commit/d3c4d69a183805eb038b4285fded45d5d2ca273d))

- **providers**: Add shared profiles to service providers
  ([#76](https://github.com/JSChronicles/anvil/pull/76),
  [`d3c4d69`](https://github.com/JSChronicles/anvil/commit/d3c4d69a183805eb038b4285fded45d5d2ca273d))

- **skills**: Update anvil skill metadata and task naming convention
  ([#76](https://github.com/JSChronicles/anvil/pull/76),
  [`d3c4d69`](https://github.com/JSChronicles/anvil/commit/d3c4d69a183805eb038b4285fded45d5d2ca273d))

- **tasks**: Add service provider inventory and audit tasks
  ([#76](https://github.com/JSChronicles/anvil/pull/76),
  [`d3c4d69`](https://github.com/JSChronicles/anvil/commit/d3c4d69a183805eb038b4285fded45d5d2ca273d))

- **tasks**: Standardize provider tasks and add bulk identity cleanup
  ([#76](https://github.com/JSChronicles/anvil/pull/76),
  [`d3c4d69`](https://github.com/JSChronicles/anvil/commit/d3c4d69a183805eb038b4285fded45d5d2ca273d))

### Performance Improvements

- **providers**: Reduce redundant API requests
  ([#76](https://github.com/JSChronicles/anvil/pull/76),
  [`d3c4d69`](https://github.com/JSChronicles/anvil/commit/d3c4d69a183805eb038b4285fded45d5d2ca273d))

### Refactoring

- **providers**: Centralize secret fingerprinting
  ([#76](https://github.com/JSChronicles/anvil/pull/76),
  [`d3c4d69`](https://github.com/JSChronicles/anvil/commit/d3c4d69a183805eb038b4285fded45d5d2ca273d))


## v0.31.0 (2026-08-12)

### Bug Fixes

- **runner**: Optimize graph result assembly ([#68](https://github.com/JSChronicles/anvil/pull/68),
  [`50b471f`](https://github.com/JSChronicles/anvil/commit/50b471ff4f6a561a8c1c6b4f92a3dea36c8714a9))

- **runner**: Preserve dependency order in mixed-scope results
  ([#68](https://github.com/JSChronicles/anvil/pull/68),
  [`50b471f`](https://github.com/JSChronicles/anvil/commit/50b471ff4f6a561a8c1c6b4f92a3dea36c8714a9))

### Chores

- **deps**: Update development tooling ([#68](https://github.com/JSChronicles/anvil/pull/68),
  [`50b471f`](https://github.com/JSChronicles/anvil/commit/50b471ff4f6a561a8c1c6b4f92a3dea36c8714a9))

- **github-actions**: Bump actions/stale in the github-actions group
  ([#66](https://github.com/JSChronicles/anvil/pull/66),
  [`c78e7c9`](https://github.com/JSChronicles/anvil/commit/c78e7c95a7edbebdee212c276aaf66061c436d1a))

- **github-actions**: Bump the github-actions group across 1 directory with 5 updates
  ([#62](https://github.com/JSChronicles/anvil/pull/62),
  [`503d786`](https://github.com/JSChronicles/anvil/commit/503d786c612ceec4ebed0b99c6f26047ea030fab))

- **pre-commit**: Bump https://github.com/astral-sh/uv-pre-commit
  ([#67](https://github.com/JSChronicles/anvil/pull/67),
  [`d58a3ed`](https://github.com/JSChronicles/anvil/commit/d58a3edc27608b4f93b4af13978f972f62c39ad9))

- **uv**: Bump pyasn1 from 0.6.3 to 0.6.4 ([#64](https://github.com/JSChronicles/anvil/pull/64),
  [`9e0718b`](https://github.com/JSChronicles/anvil/commit/9e0718b3d22363c2f66813fe0435f88cc83fc208))

- **uv**: Bump the uv-dependencies group with 14 updates
  ([#65](https://github.com/JSChronicles/anvil/pull/65),
  [`586fcf8`](https://github.com/JSChronicles/anvil/commit/586fcf8033743e450954e13c749354b1f9fef044))

### Documentation

- **anvil-task-builder**: Add payer/management-account-only concurrency reference
  ([#68](https://github.com/JSChronicles/anvil/pull/68),
  [`50b471f`](https://github.com/JSChronicles/anvil/commit/50b471ff4f6a561a8c1c6b4f92a3dea36c8714a9))

- **skills**: Align task-builder guidance with the new task model
  ([#68](https://github.com/JSChronicles/anvil/pull/68),
  [`50b471f`](https://github.com/JSChronicles/anvil/commit/50b471ff4f6a561a8c1c6b4f92a3dea36c8714a9))

- **tasks**: Demonstrate task IDs and result-driven workflows
  ([#68](https://github.com/JSChronicles/anvil/pull/68),
  [`50b471f`](https://github.com/JSChronicles/anvil/commit/50b471ff4f6a561a8c1c6b4f92a3dea36c8714a9))

### Features

- **aws**: Support management account filter keywords
  ([#68](https://github.com/JSChronicles/anvil/pull/68),
  [`50b471f`](https://github.com/JSChronicles/anvil/commit/50b471ff4f6a561a8c1c6b4f92a3dea36c8714a9))

- **tasks**: Add dependency-aware scoped task execution
  ([#68](https://github.com/JSChronicles/anvil/pull/68),
  [`50b471f`](https://github.com/JSChronicles/anvil/commit/50b471ff4f6a561a8c1c6b4f92a3dea36c8714a9))

### Refactoring

- **tasks**: Adopt the provider-neutral task runtime contract
  ([#68](https://github.com/JSChronicles/anvil/pull/68),
  [`50b471f`](https://github.com/JSChronicles/anvil/commit/50b471ff4f6a561a8c1c6b4f92a3dea36c8714a9))

### Testing

- **tasks**: Cover redesigned task execution contracts
  ([#68](https://github.com/JSChronicles/anvil/pull/68),
  [`50b471f`](https://github.com/JSChronicles/anvil/commit/50b471ff4f6a561a8c1c6b4f92a3dea36c8714a9))


## v0.30.1 (2026-07-27)

### Bug Fixes

- Expose entity metadata in result queries
  ([`7d191be`](https://github.com/JSChronicles/anvil/commit/7d191be8e7d1eb1c8132a1c0e2ab4ab0a9923196))

- Format in md files
  ([`7d191be`](https://github.com/JSChronicles/anvil/commit/7d191be8e7d1eb1c8132a1c0e2ab4ab0a9923196))

- Implemented component discovery caching
  ([`7d191be`](https://github.com/JSChronicles/anvil/commit/7d191be8e7d1eb1c8132a1c0e2ab4ab0a9923196))

- Refactor validation, context isolation, and catalog APIs
  ([`7d191be`](https://github.com/JSChronicles/anvil/commit/7d191be8e7d1eb1c8132a1c0e2ab4ab0a9923196))

- Remove ConfigBranch from target pipeline
  ([`7d191be`](https://github.com/JSChronicles/anvil/commit/7d191be8e7d1eb1c8132a1c0e2ab4ab0a9923196))

- Tighten typing for GitHub tasks and tests
  ([`7d191be`](https://github.com/JSChronicles/anvil/commit/7d191be8e7d1eb1c8132a1c0e2ab4ab0a9923196))

### Chores

- **github-actions**: Bump the github-actions group with 6 updates
  ([#60](https://github.com/JSChronicles/anvil/pull/60),
  [`5e41564`](https://github.com/JSChronicles/anvil/commit/5e4156469c60a56bd4db0f42bee5db88b578830d))

- **pre-commit**: Bump the pre-commit group with 2 updates
  ([#59](https://github.com/JSChronicles/anvil/pull/59),
  [`8c230c6`](https://github.com/JSChronicles/anvil/commit/8c230c672d67c30fbd3691d759af54336e6c0d95))


## v0.30.0 (2026-07-22)

### Bug Fixes

- Auth check for github
  ([`d935ac7`](https://github.com/JSChronicles/anvil/commit/d935ac730ae9a079582074fca909d1db378f3a48))

### Chores

- Format files
  ([`d935ac7`](https://github.com/JSChronicles/anvil/commit/d935ac730ae9a079582074fca909d1db378f3a48))

- **github-actions**: Bump the github-actions group with 4 updates
  ([#57](https://github.com/JSChronicles/anvil/pull/57),
  [`f84a0c5`](https://github.com/JSChronicles/anvil/commit/f84a0c52838db2e0565e14eaf2a1da07462f81cb))

- **pre-commit**: Bump the pre-commit group with 2 updates
  ([#55](https://github.com/JSChronicles/anvil/pull/55),
  [`dd94d11`](https://github.com/JSChronicles/anvil/commit/dd94d110607da59cd0c5a2b0e3fb6eb299029341))

- **uv**: Bump the uv-dependencies group with 7 updates
  ([#56](https://github.com/JSChronicles/anvil/pull/56),
  [`57536b5`](https://github.com/JSChronicles/anvil/commit/57536b5932a722f9cafc73e83479406b87f6f553))

### Features

- Add Azure/GCP extras and update docs
  ([`d935ac7`](https://github.com/JSChronicles/anvil/commit/d935ac730ae9a079582074fca909d1db378f3a48))

- Add target-scoped task execution
  ([`d935ac7`](https://github.com/JSChronicles/anvil/commit/d935ac730ae9a079582074fca909d1db378f3a48))

- Github caching
  ([`d935ac7`](https://github.com/JSChronicles/anvil/commit/d935ac730ae9a079582074fca909d1db378f3a48))

- GitHub credential chain/profile model
  ([`d935ac7`](https://github.com/JSChronicles/anvil/commit/d935ac730ae9a079582074fca909d1db378f3a48))

- Require task detail docstrings and revamp examples
  ([`d935ac7`](https://github.com/JSChronicles/anvil/commit/d935ac730ae9a079582074fca909d1db378f3a48))

- Single-flight GitHub installation client builds
  ([`d935ac7`](https://github.com/JSChronicles/anvil/commit/d935ac730ae9a079582074fca909d1db378f3a48))

- Unify component discovery and remove legacy loaders
  ([`d935ac7`](https://github.com/JSChronicles/anvil/commit/d935ac730ae9a079582074fca909d1db378f3a48))

- **cli**: Remove anvil graph command
  ([`d935ac7`](https://github.com/JSChronicles/anvil/commit/d935ac730ae9a079582074fca909d1db378f3a48))

### Refactoring

- **runner**: Remove legacy AWS execution path
  ([`d935ac7`](https://github.com/JSChronicles/anvil/commit/d935ac730ae9a079582074fca909d1db378f3a48))


## v0.29.2 (2026-06-23)

### Bug Fixes

- Base session
  ([`1b8fd06`](https://github.com/JSChronicles/anvil/commit/1b8fd0688d4eda0f31629f17432a2ae847817918))


## v0.29.1 (2026-06-18)

### Bug Fixes

- Base session
  ([`c29ab22`](https://github.com/JSChronicles/anvil/commit/c29ab224dc06eb9269d3c6bbbc30d7e8d17263b2))


## v0.29.0 (2026-06-17)

### Features

- Add assume_role_in_management for organizations
  ([#52](https://github.com/JSChronicles/anvil/pull/52),
  [`a74c830`](https://github.com/JSChronicles/anvil/commit/a74c8309bc0d33c80c90ec8ec27de4adeffbdc94))


## v0.28.2 (2026-06-11)

### Bug Fixes

- Capture plugin discovery issues and lazy-load callables
  ([#50](https://github.com/JSChronicles/anvil/pull/50),
  [`adbf7ac`](https://github.com/JSChronicles/anvil/commit/adbf7ac8291a6fc38c584a47d1772a8a249710df))

- Expose validation errors and tighten import errors
  ([#50](https://github.com/JSChronicles/anvil/pull/50),
  [`adbf7ac`](https://github.com/JSChronicles/anvil/commit/adbf7ac8291a6fc38c584a47d1772a8a249710df))

### Documentation

- Add caching section and minor README fixes ([#49](https://github.com/JSChronicles/anvil/pull/49),
  [`ec09255`](https://github.com/JSChronicles/anvil/commit/ec092553fa055f9549393a545cc711f9640782ee))


## v0.28.1 (2026-06-09)

### Bug Fixes

- Add post_run processors to example configs ([#48](https://github.com/JSChronicles/anvil/pull/48),
  [`5302d04`](https://github.com/JSChronicles/anvil/commit/5302d04bac6e9d9a6d110c3261d6257c0416f3cb))


## v0.28.0 (2026-06-09)

### Features

- Refactor loader design
  ([`8e916d7`](https://github.com/JSChronicles/anvil/commit/8e916d7aff7903c50193e27cdcc5f43c040bada3))


## v0.27.0 (2026-06-09)

### Features

- Add processor listing to unified list CLI
  ([`a84ebe7`](https://github.com/JSChronicles/anvil/commit/a84ebe71af2f0694ac52f26e18a63bd481f98b96))


## v0.26.0 (2026-06-03)

### Chores

- **github-actions**: Bump the github-actions group with 4 updates
  ([#44](https://github.com/JSChronicles/anvil/pull/44),
  [`0ab837b`](https://github.com/JSChronicles/anvil/commit/0ab837b5ccac2f70ec626f78eea501ca13fa3681))

- **uv**: Bump idna from 3.11 to 3.15 ([#42](https://github.com/JSChronicles/anvil/pull/42),
  [`f289908`](https://github.com/JSChronicles/anvil/commit/f289908800d7dffa92481e9f68320c45b1a426e1))

- **uv**: Bump the uv-dependencies group with 5 updates
  ([#43](https://github.com/JSChronicles/anvil/pull/43),
  [`258157f`](https://github.com/JSChronicles/anvil/commit/258157f9fd15f42c27afef07722dcdb8c0c72cb0))

- **uv**: Bump urllib3 from 2.6.3 to 2.7.0 ([#41](https://github.com/JSChronicles/anvil/pull/41),
  [`f0a9fca`](https://github.com/JSChronicles/anvil/commit/f0a9fca93508554c084df173e4e497774194439b))

### Features

- **tasks**: Add list_lambdas_by_runtime task and config
  ([#45](https://github.com/JSChronicles/anvil/pull/45),
  [`6126f8d`](https://github.com/JSChronicles/anvil/commit/6126f8d35361875c9b0daf020be693f47ea1d3ce))


## v0.25.0 (2026-05-04)

### Features

- Simplify result queries and add smart reruns
  ([#38](https://github.com/JSChronicles/anvil/pull/38),
  [`567ee81`](https://github.com/JSChronicles/anvil/commit/567ee8148e8a8d40cb19cb506989e05e4f3cb76d))


## v0.24.0 (2026-05-03)

### Features

- Add organization region selectors ([#37](https://github.com/JSChronicles/anvil/pull/37),
  [`4587dca`](https://github.com/JSChronicles/anvil/commit/4587dca556a00d2b9f64932f8d829c94cab51712))


## v0.23.2 (2026-05-02)

### Bug Fixes

- **release**: Keep uv.lock synced during releases
  ([`8ec2791`](https://github.com/JSChronicles/anvil/commit/8ec2791a3b8c399b194defef6a0b55997a605eba))


## v0.23.1 (2026-05-02)

### Bug Fixes

- **release**: Remove uv.lock release asset upload
  ([`a18f4ed`](https://github.com/JSChronicles/anvil/commit/a18f4ed20d8c4ff33fbc42d39f8c4f35cfbc58c3))


## v0.23.0 (2026-05-01)

### Chores

- **deps**: Bump the github-actions group with 4 updates
  ([#26](https://github.com/JSChronicles/anvil/pull/26),
  [`b8233f7`](https://github.com/JSChronicles/anvil/commit/b8233f7a9744289580d1609a4ed5f897c17d64d5))

- **deps-dev**: Bump prek in the uv-dependencies group
  ([#25](https://github.com/JSChronicles/anvil/pull/25),
  [`bf178f5`](https://github.com/JSChronicles/anvil/commit/bf178f530b02f745a6025d9d534616030094223e))

- **uv**: Bump prek from 0.3.9 to 0.3.10 in the uv-dependencies group
  ([#33](https://github.com/JSChronicles/anvil/pull/33),
  [`99303de`](https://github.com/JSChronicles/anvil/commit/99303de9faf0b4ab43399051adcaca68fd82f15d))

### Features

- (results) add JSONL result queries ([#34](https://github.com/JSChronicles/anvil/pull/34),
  [`f0f6a42`](https://github.com/JSChronicles/anvil/commit/f0f6a42796a859a4bf1a80acb324a4caa7b26aca))


## v0.22.0 (2026-04-25)

### Features

- Cache optimizations ([#24](https://github.com/JSChronicles/anvil/pull/24),
  [`e1cf92c`](https://github.com/JSChronicles/anvil/commit/e1cf92c85310aa020f32b371ca4637076b26a4f4))


## v0.21.0 (2026-04-24)

### Features

- Engine phase timings ([#22](https://github.com/JSChronicles/anvil/pull/22),
  [`56486c1`](https://github.com/JSChronicles/anvil/commit/56486c1cfb8d05b3c9c1a6bf8d5976a0882a7e60))


## v0.20.0 (2026-04-22)

### Features

- Add bounded parallel region execution ([#20](https://github.com/JSChronicles/anvil/pull/20),
  [`08d955d`](https://github.com/JSChronicles/anvil/commit/08d955ddb04c5890fa6989bafbf1caba93acdde8))


## v0.19.1 (2026-04-11)

### Bug Fixes

- Test release automation ([#18](https://github.com/JSChronicles/anvil/pull/18),
  [`d1097ec`](https://github.com/JSChronicles/anvil/commit/d1097ecb4b8ff706550fd1c1c1ea33026f7f811a))
