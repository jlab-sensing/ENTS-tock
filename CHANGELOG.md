# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/2.0.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).


## [Unreleased] - No date

### Added

- App to clear LoRaWAN devices nonces [#25](i25)
- Retry on timesync request [#28](i28)
- Added `CONTRIBUTING.md` with remote dev env docs [#44](i44)
- Synced reset between stm32 and esp32 [#46](i46)
- Docs site improvements: getting started guide, documentation map, and navigation [#50](i50)
- Add install script for tock kernel [#51](i51)
- Added LoRaWAN heartbeat and `Makefile` vars for static params [#53](i53)
- Reset on downlink to `fport = 4` [#52](i52)
- Size optimizations on `core` app [#83](i83)
- Doxygen and Sphinx documentation builds, published to GitHub Pages [#80](i80)- Added `SECURITY.md` and documented test policy for OpenSSF badge criteria
- `serial_logger` tool for debugging [#115](pr115)
- Add code profiling tools [#118](pr118)

[i25]: https://github.com/jlab-sensing/ENTS-tock/pull/25
[i28]: https://github.com/jlab-sensing/ENTS-tock/pull/28
[i44]: https://github.com/jlab-sensing/ENTS-tock/pull/44
[i46]: https://github.com/jlab-sensing/ENTS-tock/pull/46
[i50]: https://github.com/jlab-sensing/ENTS-tock/issues/50
[i51]: https://github.com/jlab-sensing/ENTS-tock/pull/51
[i52]: https://github.com/jlab-sensing/ENTS-tock/issues/52
[i53]: https://github.com/jlab-sensing/ENTS-tock/pull/53
[i83]: https://github.com/jlab-sensing/ENTS-tock/pull/83
[i80]: https://github.com/jlab-sensing/ENTS-tock/pull/80
[pr115]: https://github.com/jlab-sensing/ENTS-tock/pull/115
[pr118]: https://github.com/jlab-sensing/ENTS-tock/pull/118

## [3.0.0] - 2026-06-19

[3.0.0](https://github.com/jlab-sensing/ENTS-tock/compare/v1.1.2...v2.0.0)

Minimum viable product for measuring power and bme280 with data sent over LoRaWAN.

