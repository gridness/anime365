# Changelog

## [0.2.10](https://github.com/gridness/anime365/compare/v0.2.9...v0.2.10) (2026-12-30)


### Features

* **sync,cli,skill:** step AniList progress jumps sequentially for feed ranges ([846dd41](https://github.com/gridness/anime365/commit/846dd414dae44319ed40321ad505be301ecb1056))

## [0.2.9](https://github.com/gridness/anime365/compare/v0.2.8...v0.2.9) (2026-12-29)


### Features

* **cli,subs,skill:** add moment command, offset-aligned subs audit, text renderer fixes, and tracked pre-push hook ([9002e0f](https://github.com/gridness/anime365/commit/9002e0f839284dc7488615c3726ef71322316a97))

## [0.2.8](https://github.com/gridness/anime365/compare/v0.2.7...v0.2.8) (2026-12-26)


### Bug Fixes

* **sync:** refresh stale baselines on equal pairs and guard higher_progress rewatch merges ([b74166c](https://github.com/gridness/anime365/commit/b74166cb63b62176416076bc7e5f0531ccae8320))

## [0.2.7](https://github.com/gridness/anime365/compare/v0.2.6...v0.2.7) (2026-12-26)


### Features

* **cli,skill:** add play --at/--pause, align subsecond frames timestamps, and tighten skill steering ([cdd9207](https://github.com/gridness/anime365/commit/cdd9207ef19eed8d331f0df358d56cde8412ebc5))

## [0.2.6](https://github.com/gridness/anime365/compare/v0.2.5...v0.2.6) (2026-12-26)


### Features

* **cli,skill:** add prefs filters, track duration, streams summary, text renderers, and contract gates ([6ac3d92](https://github.com/gridness/anime365/commit/6ac3d928fc835891412d8fbd77d1aeb10ac407a3))

## [0.2.5](https://github.com/gridness/anime365/compare/v0.2.4...v0.2.5) (2026-12-26)


### Features

* **subs,ci:** add subs audit, ty/contract/live-smoke gates, and agent steering ([03bd5ed](https://github.com/gridness/anime365/commit/03bd5ed7ef27c42ddafe4ff35286982904accf11))

## [0.2.4](https://github.com/gridness/anime365/compare/v0.2.3...v0.2.4) (2026-12-26)


### Bug Fixes

* **client,cli:** handle PHP sparse-array dicts, 1000-row pagination, author matching, and DB/subtitle bugs ([418f776](https://github.com/gridness/anime365/commit/418f7768c089a04af431d254e0ee3f17df485e3b))

## [0.2.3](https://github.com/gridness/anime365/compare/v0.2.2...v0.2.3) (2026-12-26)


### Features

* **db:** add native SQLite PRAGMA user_version migrations ([abc75a7](https://github.com/gridness/anime365/commit/abc75a74aad2096b5cde7adc89eadddb28db16af))

## [0.2.2](https://github.com/gridness/anime365/compare/v0.2.1...v0.2.2) (2026-12-26)


### Features

* **prefs:** add per-episode studio prefs and progressive play fallback ([9ac2f24](https://github.com/gridness/anime365/commit/9ac2f2447a0341cf8d7a7ede20c29e1937557d2f))

## [0.2.1](https://github.com/gridness/anime365/compare/v0.2.0...v0.2.1) (2026-12-26)


### Features

* **cli:** add frames, coverage, sync --prune, batch update, --all/--path-only, and skill schemas ([594417b](https://github.com/gridness/anime365/commit/594417b392e55dc13f5e13b39236a2e507889fc9))

## [0.2.0](https://github.com/gridness/anime365/compare/v0.1.3...v0.2.0) (2026-12-25)


### ⚠ BREAKING CHANGES

* migrate to AI-first Typer CLI and bundled agent skill

### Features

* migrate to AI-first Typer CLI and bundled agent skill ([795466f](https://github.com/gridness/anime365/commit/795466f6b484714e6a0b6f386087350a375d9ede))


### Documentation

* **readme:** add Ask your agent install section and fix Linux log_dir test ([a453c93](https://github.com/gridness/anime365/commit/a453c9332ac8b1effd0c52fa1a45e50e99a2958c))

## [0.1.3](https://github.com/gridness/anime365-mcp/compare/v0.1.2...v0.1.3) (2026-12-25)


### Features

* **mcp:** compact payloads, diff/sub filters, and extract_audio_clip ([6e07c57](https://github.com/gridness/anime365-mcp/commit/6e07c575f56130d5d7d8c7f627d58681efc2f502))

## [0.1.2](https://github.com/gridness/anime365-mcp/compare/v0.1.1...v0.1.2) (2026-12-25)


### Bug Fixes

* **playback:** attach subtitles on cold cache and fix IINA/mpv subtitle flags ([7c69642](https://github.com/gridness/anime365-mcp/commit/7c696425e98677f6229352863a1b185c2ea19c79))

## [0.1.1](https://github.com/gridness/anime365-mcp/compare/v0.1.0...v0.1.1) (2026-12-25)


### Bug Fixes

* resolve Fribb schema, AniList stats/rate-limits, FTS5 escaping, and Anime365 lookups ([e1f71ea](https://github.com/gridness/anime365-mcp/commit/e1f71ea5528e9c7c86bc20cb88807d99dc41671b))

## 0.1.0 (2026-12-25)


### Features

* initial Anime365 + AniList FastMCP server, 2-way sync daemon, and subtitle toolkit ([4e864e5](https://github.com/gridness/anime365-mcp/commit/4e864e5cc3760643c69bb26bd8106422cc562660))


### Bug Fixes

* **auth:** fix Anime365 token verification, add interactive email/password login, and test CLI auth ([c86db19](https://github.com/gridness/anime365-mcp/commit/c86db19de8f0d3e5459a06d4110b98550e39f580))

## Changelog

All notable changes to this project will be documented in this file.
