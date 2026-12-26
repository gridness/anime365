# Coding Standards (Review Checklist)

Read during fresh-eyes diff review before committing or shipping. Every rule below is a judgement call; mechanical invariants (format, lint, types, lockfile, version alignment, `SKILL.md` CLI/flag/shape drift, `--text` renderers, standalone `--tid`, `db.py` `executescript()` / `busy_timeout` order) are enforced by `just check`.

## 1. Real-World Contract Fidelity

- Any change to Anime365 REST parsing, AniList GraphQL queries, Fribb ingestion, or external binary flags (`iina-cli`, `mpv`, `ffmpeg`) must be verified against a recorded real payload in `tests/fixtures/` or a live read-only assertion in `tests/test_smoke_live.py`.
- Hand-written clean mocks (`Fake*` / `respx`) are insufficient on their own when changing upstream wire shapes, pagination limits (e.g., Anime365's 1000-row `/translations` cap, PHP sparse-array dicts `{"0": ...}`, `[]` empty objects), or GraphQL enums.

## 2. Cache, Fallback, and State Symmetry

- Every caching change must test both cold-cache and warm-cache paths and return identical required fields (such as `raw_path`).
- Fallback logic in track/studio resolution must preserve explicit user constraints (e.g., `--type subRu` never silently degrades into dub) and degrade progressively (`quality` → `author` → `author+quality`).
- Subtitle operations that inspect signs (`--signs`, `subs audit`) must keep SQLite `subtitle_fts` populated strictly with clean dialogue.
- Any structural change to cached JSON blobs (e.g., `translation_cache`) must bump its cache version constant to invalidate stale user rows automatically.

## 3. SQLite Migrations & URI Safety

- Never alter existing tables via `CREATE TABLE IF NOT EXISTS` edits; add an ordered entry to `MIGRATIONS` in `db.py` and bump `SCHEMA_VERSION`.
- Run migration DDL inside `BEGIN IMMEDIATE ... COMMIT`, commit before toggling `PRAGMA foreign_keys=OFF`, and always `rollback()` on error.
- Sync SQLite connections opening user paths via URI must percent-encode special characters (`#`, `?`).

## 4. CLI Contract & Error Semantics

- Classify errors accurately in `service.py`: upstream parse/schema failures (`pydantic.ValidationError`, `SchemaVersionError`) → `EXIT_ERROR` (`1`), invalid CLI flags/input → `EXIT_USAGE` (`2`), missing entities → `EXIT_NOT_FOUND` (`3`), auth → `EXIT_AUTH` (`4`), rate-limit/network → `EXIT_RATE_LIMIT` (`5`).
- Every new or changed CLI behavior or output shape must have accurate guidance and examples in `skills/anime365/SKILL.md` in the same change.

## 5. Single Source of Truth

- Keep shared domain logic (author matching, episode number parsing, scope normalization, timestamp parsing) in one authoritative helper instead of duplicating variants across `watchability.py`, `subtitles.py`, `db.py`, and `service.py`.
- Keep test doubles honest: prefer real `Store` + recorded fixtures over sprawling `Fake*` classes wherever feasible.

## 6. Release Hygiene

- Classify every commit prefix from `git diff` (the review must report whether the diff is breaking; per `release-please-config.json`, pre-1.0 breaking changes bump minor `0.X.0` instead of `1.0.0`, `feat:` bumps patch `0.x.Y`, and `1.0.0` requires an explicit `Release-As: 1.0.0` footer):
  - `feat!:` / `fix!:` (scoped e.g. `feat(cli)!:`, or `BREAKING CHANGE:` footer; `!` on any type triggers a breaking bump) — breaking contract changes: removed/renamed commands, flags, or env vars, changed default output shapes, removed/renamed JSON keys or incompatible value-type changes, altered exit codes (`0..5`), or incompatible DB/config/Keychain formats.
  - `feat:` / `fix:` / `perf:` — backwards-compatible additions, bug fixes, or performance wins (new commands, optional flags, additive JSON keys) → patch `0.x.Y`.
  - `refactor:` / `docs:` — also cut a patch `0.x.Y` release (`hidden: false`); use `chore:` or `ci:` for internal/non-releasing maintenance and agent-doc updates (`hidden: true`).
- Never merge a `release-please` PR (`gh pr merge`) before `main` CI is green and review findings are resolved (`ci.yml` skips duplicate `release-please--*` PR runs; `release.yml` re-verifies on the tag).
