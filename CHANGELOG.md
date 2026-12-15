# Changelog

## [3.4.2](https://github.com/binarylogic/py-trinnov-altitude/compare/v3.4.1...v3.4.2) (2026-12-15)


### Bug Fixes

* supervise bootstrap and wake in background sessions ([0c7f242](https://github.com/binarylogic/py-trinnov-altitude/commit/0c7f2424f388e4e8fa2bce44e882fd21c458a57e))

## [3.4.1](https://github.com/binarylogic/py-trinnov-altitude/compare/v3.4.0...v3.4.1) (2026-09-25)


### Bug Fixes

* normalize protocol replies and confirm upmixer changes ([#60](https://github.com/binarylogic/py-trinnov-altitude/issues/60)) ([3283117](https://github.com/binarylogic/py-trinnov-altitude/commit/328311798efc724f50a5e9cf07245475263ecc39))

## [3.4.0](https://github.com/binarylogic/py-trinnov-altitude/compare/v3.3.12...v3.4.0) (2026-09-17)


### Features

* make Wake-on-LAN packet routing configurable ([#58](https://github.com/binarylogic/py-trinnov-altitude/issues/58)) ([2579c1e](https://github.com/binarylogic/py-trinnov-altitude/commit/2579c1e16dbde36577ba659b117fdee88c81cb9a))


### Documentation

* explain acknowledged shutdown and asynchronous wake ([#56](https://github.com/binarylogic/py-trinnov-altitude/issues/56)) ([12a13b0](https://github.com/binarylogic/py-trinnov-altitude/commit/12a13b0dcf4db78fa3369f84ce07f4694fbd18b4))

## [3.3.12](https://github.com/binarylogic/py-trinnov-altitude/compare/v3.3.11...v3.3.12) (2026-09-16)


### Bug Fixes

* preserve shutdown acknowledgement and wait before waking ([#54](https://github.com/binarylogic/py-trinnov-altitude/issues/54)) ([bf93030](https://github.com/binarylogic/py-trinnov-altitude/commit/bf93030b04c9b80809f3f6949bcddc5a77877c51))

## [3.3.11](https://github.com/binarylogic/py-trinnov-altitude/compare/v3.3.10...v3.3.11) (2026-08-18)


### Bug Fixes

* publish catalog refreshes atomically ([#52](https://github.com/binarylogic/py-trinnov-altitude/issues/52)) ([13b3a86](https://github.com/binarylogic/py-trinnov-altitude/commit/13b3a86a9c2485ca09a2188a03790d5f8d371e6b))

## [3.3.10](https://github.com/binarylogic/py-trinnov-altitude/compare/v3.3.9...v3.3.10) (2026-08-16)


### Bug Fixes

* retry bootstrap connection failures ([#48](https://github.com/binarylogic/py-trinnov-altitude/issues/48)) ([127123c](https://github.com/binarylogic/py-trinnov-altitude/commit/127123cd43bea4fc2846ca1c0d2447e8436978bb))

## [3.3.9](https://github.com/binarylogic/py-trinnov-altitude/compare/v3.3.8...v3.3.9) (2026-07-30)


### Bug Fixes

* redact credentials in unknown messages ([#44](https://github.com/binarylogic/py-trinnov-altitude/issues/44)) ([6287893](https://github.com/binarylogic/py-trinnov-altitude/commit/628789354f854127528dd38ef6213d411864788a))

## [3.3.8](https://github.com/binarylogic/py-trinnov-altitude/compare/v3.3.7...v3.3.8) (2026-07-29)


### Bug Fixes

* preserve commanded off lifecycle state ([#42](https://github.com/binarylogic/py-trinnov-altitude/issues/42)) ([231ff46](https://github.com/binarylogic/py-trinnov-altitude/commit/231ff46bebd5258630045931d9ade72530e93354))

## [3.3.7](https://github.com/binarylogic/py-trinnov-altitude/compare/v3.3.6...v3.3.7) (2026-07-29)


### Bug Fixes

* reconcile state independently of push traffic ([#40](https://github.com/binarylogic/py-trinnov-altitude/issues/40)) ([7c928bc](https://github.com/binarylogic/py-trinnov-altitude/commit/7c928bc675ec435697fbbc08b7b6ca09cd3e5a9c))

## [3.3.6](https://github.com/binarylogic/py-trinnov-altitude/compare/v3.3.5...v3.3.6) (2026-06-28)


### Bug Fixes

* detect and reconnect dead control connections ([8d43e65](https://github.com/binarylogic/py-trinnov-altitude/commit/8d43e65c4e081569bf8127924186726deed3c593))

## [3.3.5](https://github.com/binarylogic/py-trinnov-altitude/compare/v3.3.4...v3.3.5) (2026-06-18)


### Bug Fixes

* simplify volume command flow ([b555104](https://github.com/binarylogic/py-trinnov-altitude/commit/b555104f9d60af0570a8490a915b04f02c9df76b))

## [3.3.4](https://github.com/binarylogic/py-trinnov-altitude/compare/v3.3.3...v3.3.4) (2026-06-17)


### Bug Fixes

* avoid repeated preset load commands ([d4f5d1a](https://github.com/binarylogic/py-trinnov-altitude/commit/d4f5d1a93ddef3662adbe1271a159041b19373c5))

## [3.3.3](https://github.com/binarylogic/py-trinnov-altitude/compare/v3.3.2...v3.3.3) (2026-06-15)


### Bug Fixes

* converge idempotent commands by readback ([#32](https://github.com/binarylogic/py-trinnov-altitude/issues/32)) ([10e3833](https://github.com/binarylogic/py-trinnov-altitude/commit/10e38339a0aa7da9811b18ec540f5a3fcea223cc))

## [3.3.2](https://github.com/binarylogic/py-trinnov-altitude/compare/v3.3.1...v3.3.2) (2026-05-31)


### Bug Fixes

* reduce runtime readiness listener complexity ([ff03042](https://github.com/binarylogic/py-trinnov-altitude/commit/ff03042da90ac7d44dc21ae331d7eafe8e77802c))

## [3.3.1](https://github.com/binarylogic/py-trinnov-altitude/compare/v3.3.0...v3.3.1) (2026-05-31)


### Bug Fixes

* keep synced runtime power ready ([0e2c46e](https://github.com/binarylogic/py-trinnov-altitude/commit/0e2c46eb5476744e24830d0163904029cced0dc1))

## [3.3.0](https://github.com/binarylogic/py-trinnov-altitude/compare/v3.2.5...v3.3.0) (2026-05-30)


### Features

* expose explicit runtime lifecycle state ([63b7c8a](https://github.com/binarylogic/py-trinnov-altitude/commit/63b7c8ad9a5bc086b3b3f7cddc22bc3be829d2d8))

## [3.2.5](https://github.com/binarylogic/py-trinnov-altitude/compare/v3.2.4...v3.2.5) (2026-03-16)


### Bug Fixes

* refresh selector state from authoritative protocol messages ([873d4e7](https://github.com/binarylogic/py-trinnov-altitude/commit/873d4e7bd5eeef9d3d8f480b6a9fffc810a93a49))
* refresh selector state inline after preset load hints ([6fd605d](https://github.com/binarylogic/py-trinnov-altitude/commit/6fd605d863dd4012166293615bf24cf3365ba502))

## [3.2.4](https://github.com/binarylogic/py-trinnov-altitude/compare/v3.2.3...v3.2.4) (2026-03-11)


### Bug Fixes

* poll source state until it converges ([bd5b74f](https://github.com/binarylogic/py-trinnov-altitude/commit/bd5b74f07dff299ef48954c16bcd27dbcff7df32))
* refresh upmixer state after changes ([333fb78](https://github.com/binarylogic/py-trinnov-altitude/commit/333fb78a64757490a6f41e72d628b28755927739))
* stabilize source selection state ([23cef2f](https://github.com/binarylogic/py-trinnov-altitude/commit/23cef2f6dbf7c994d21bd116623eb4aaf987cdd6))

## [3.2.3](https://github.com/binarylogic/py-trinnov-altitude/compare/v3.2.2...v3.2.3) (2026-03-10)


### Bug Fixes

* ignore ci startup noise and harden disconnect shutdown ([#19](https://github.com/binarylogic/py-trinnov-altitude/issues/19)) ([9fea9a7](https://github.com/binarylogic/py-trinnov-altitude/commit/9fea9a77af0285dfab99775e190fe5ccf5b9e146))

## [3.2.2](https://github.com/binarylogic/py-trinnov-altitude/compare/v3.2.1...v3.2.2) (2026-03-10)


### Bug Fixes

* separate configured and active upmixer state ([7ea0bc8](https://github.com/binarylogic/py-trinnov-altitude/commit/7ea0bc84cb1dc7005a7871cab9b593038c3a6cd1))

## [3.2.1](https://github.com/binarylogic/py-trinnov-altitude/compare/v3.2.0...v3.2.1) (2026-03-09)


### Bug Fixes

* harden altitude ci startup source bootstrap ([e2b8f71](https://github.com/binarylogic/py-trinnov-altitude/commit/e2b8f71ca84537f8cf3f6edd1d7863b74c1fd680))

## [3.2.0](https://github.com/binarylogic/py-trinnov-altitude/compare/v3.1.3...v3.2.0) (2026-03-01)


### Features

* formalize protocol layering and observability ([d092fda](https://github.com/binarylogic/py-trinnov-altitude/commit/d092fdacd476d054e9d08f108e430c83bc28fe8a))


### Bug Fixes

* harden source index parsing and label quality precedence ([592c62f](https://github.com/binarylogic/py-trinnov-altitude/commit/592c62f57f254e79e06ea734617e6de6c4d81adb))

## [3.1.3](https://github.com/binarylogic/py-trinnov-altitude/compare/v3.1.2...v3.1.3) (2026-02-28)


### Bug Fixes

* format canonical event definitions ([baef0ca](https://github.com/binarylogic/py-trinnov-altitude/commit/baef0ca694fbf923526281b3cd20501656d41a33))
* normalize protocol semantics with altitude_ci quirk profile ([14de9cf](https://github.com/binarylogic/py-trinnov-altitude/commit/14de9cfc0058f4372a01cfbd87e03f871680ea7e))


### Documentation

* add AGENTS guidance for release and protocol workflow ([59e8e26](https://github.com/binarylogic/py-trinnov-altitude/commit/59e8e26ac2c501c31f192bbb4e898fbf2e8c56de))

## [3.1.2](https://github.com/binarylogic/py-trinnov-altitude/compare/v3.1.1...v3.1.2) (2026-02-28)


### Bug Fixes

* parse optsource variants with and without trailing OK ([db06676](https://github.com/binarylogic/py-trinnov-altitude/commit/db066769b77d7ed6749e3ee1e4b6068af9402872))

## [3.1.1](https://github.com/binarylogic/py-trinnov-altitude/compare/v3.1.0...v3.1.1) (2026-02-28)

### Fixed

- parse Altitude CI index-only source updates (`PROFILE -1`) as current source state
- preserve negative current preset indices from protocol (`CURRENT_PRESET -1`)
- bootstrap with `get_current_state` to populate catalogs deterministically on startup

## [3.1.0](https://github.com/binarylogic/py-trinnov-altitude/compare/v3.0.0...v3.1.0) (2026-02-27)

### Features

- add `command_bridge` helpers for Home Assistant command parsing, normalization, and enum coercion

## [3.0.0](https://github.com/binarylogic/py-trinnov-altitude/compare/v2.0.1...v3.0.0) (2026-02-27)


### ⚠ BREAKING CHANGES

* add strict protocol surface and HA adapter/bridge APIs

### Features

* add strict protocol surface and HA adapter/bridge APIs ([f790a62](https://github.com/binarylogic/py-trinnov-altitude/commit/f790a62855e0153879bff91562d7861d185d1122))

## 2.0.1 - 2026-02-27

### Fixed

- Allow initial sync when devices emit current preset/source indices without full catalog clear messages (Altitude CI compatibility).
- Add regression coverage for Altitude CI-style startup streams.

## 2.0.0 - 2026-02-27

### Breaking

- Removed compatibility modules and legacy imports (`trinnov_altitude.trinnov_altitude`, `trinnov_altitude.messages`).
- Replaced old connection/listening lifecycle with `start()`, `wait_synced()`, and `stop()`.
- Moved runtime values under `client.state`.
- `source_set_by_name()` now raises `ValueError` when source is unknown.

### Added

- New layered architecture: protocol parser, transport, state model, client orchestrator.
- Deterministic reconnect loop with capped exponential backoff and jitter.
- Optional command ACK flow (`client.command(..., wait_for_ack=True)`).
- Callback exception isolation.
- New deterministic test suite for lifecycle, reconnect, ack, and parser behavior.

### Changed

- Removed import-time logging side effects.
- Updated documentation and added migration guide.
- Modernized tooling to `pyproject.toml` + `uv` + `hatchling` (removed `setup.py`, `setup.cfg`, `requirements-dev.txt`, `ruff.toml`).
