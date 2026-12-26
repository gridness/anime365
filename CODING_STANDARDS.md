# Coding Standards (Review Checklist)

Read during fresh-eyes diff review before committing or shipping. Every rule below must be checked against the diff; skip anything already enforced by `ruff`, `ty`, or `pytest`.

## 1. Real-World Contract Fidelity

- Any change to Anime365 REST parsing, AniList GraphQL queries, Fribb ingestion, or external binary flags (`iina-cli`, `mpv`, `ffmpeg`) must be verified against a recorded real payload in `tests/fixtures/` or a live read-only assertion in `tests/test_smoke_live.py`.
- Hand-written clean mocks (`Fake*` / `respx`) are insufficient on their own when changing upstream wire shapes, pagination limits (e.g., Anime365's 1000-row `/translations` cap, PHP sparse-array dicts `{"0": ...}`, `[]` empty objects), or GraphQL enums.

## 2. Cache, Fallback, and State Symmetry

- Every caching change must test both cold-cache and warm-cache paths and return identical required fields (such as `raw_path`).
- Fallback logic in track/studio resolution must preserve explicit user constraints (e.g., `--type subRu` never silently degrades into dub) and degrade progressively (`quality` → `author` → `author+quality`).
- Subtitle operations that inspect signs (`--signs`, `subs audit`) must keep SQLite `subtitle_fts` populated strictly with clean dialogue.
- Any structural change to cached JSON blobs (e.g., `translation_cache`) must bump its cache version constant to invalidate stale user rows automatically.

## 3. SQLite Safety & Migrations

- Set `PRAGMA busy_timeout` before `PRAGMA journal_mode=WAL` so concurrent CLI/daemon startups wait instead of failing immediately.
- Never alter existing tables via `CREATE TABLE IF NOT EXISTS` edits; add an ordered entry to `MIGRATIONS` in `db.py` and bump `SCHEMA_VERSION`.
- Execute migration DDL one statement at a time inside `BEGIN IMMEDIATE ... COMMIT` (never `executescript()`), commit before toggling `PRAGMA foreign_keys=OFF`, and always `rollback()` on error.
- Sync SQLite connections opening user paths via URI must percent-encode special characters (`#`, `?`).

## 4. CLI Contract & Error Semantics

- Classify errors accurately in `service.py`: upstream parse/schema failures (`pydantic.ValidationError`, `SchemaVersionError`) → `EXIT_ERROR` (`1`), invalid CLI flags/input → `EXIT_USAGE` (`2`), missing entities → `EXIT_NOT_FOUND` (`3`), auth → `EXIT_AUTH` (`4`), rate-limit/network → `EXIT_RATE_LIMIT` (`5`).
- Commands accepting standalone `--tid` / `--tids` (`play`, `stream-url`, `clip`, `frames`, `subs get`, `subs audit`) must work without requiring `query` or `--a365`/`--al`/`--mal`.
- Every new or changed CLI command, flag, or output JSON shape must be reflected in `skills/anime365/SKILL.md` in the same change.

## 5. Single Source of Truth

- Keep shared domain logic (author matching, episode number parsing, scope normalization, timestamp parsing) in one authoritative helper instead of duplicating variants across `watchability.py`, `subtitles.py`, `db.py`, and `service.py`.
- Keep test doubles honest: prefer real `Store` + recorded fixtures over sprawling `Fake*` classes wherever feasible.

## 6. Release Hygiene

- Never merge a `release-please` PR (`gh pr merge`) before `main` CI is green and review findings are resolved (`ci.yml` skips duplicate `release-please--*` PR runs; `release.yml` re-verifies on the tag).
- Keep `pyproject.toml`, `src/anime365_cli/__init__.py`, `skills/anime365/SKILL.md`, and `uv.lock` versions aligned (let `release-please` bump all four atomically).
