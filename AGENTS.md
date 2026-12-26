# anime365

AI-first Python 3.12+ Typer CLI (`anime365`), SQLite WAL/FTS5 store, and bundled agent skill (`skills/anime365/SKILL.md`). Always run Python via `uv run` (never bare `python3`).

## Module Map

- `src/anime365_cli/cli.py` — Typer commands/flags (keep startup lazy; `subs quotes` uses stdlib-only fast path unless `--completed`).
- `src/anime365_cli/cli_output.py` — JSON stdout, structured stderr, semantic exit codes (`0..5`), `--text` renderers.
- `src/anime365_cli/config.py` — `Settings`, OS-native `platformdirs` paths, Keychain/env tokens, JWT expiry inspection.
- `src/anime365_cli/runtime.py` — `AppContext` lazy wiring of `Store`, clients, and engines.
- `src/anime365_cli/service.py` — Transport-agnostic service facade & `classify_error`.
- `src/anime365_cli/anime365_client.py` — Anime365 REST client, resilient Pydantic models (PHP sparse dicts/`[]` coercions), shared `author_matches_text` / `parse_main_episode_int`.
- `src/anime365_cli/anilist_client.py` — AniList GraphQL client, adaptive rate limiter, Viewer cache.
- `src/anime365_cli/db.py` — `Store`, native `PRAGMA user_version` migrations (`MIGRATIONS`), FTS5, studio prefs.
- `src/anime365_cli/resolver.py` — AniList ↔ Anime365 ↔ MAL/Fribb ID resolution and split-season overrides.
- `src/anime365_cli/sync_engine.py` — 3-way merge sync and `--prune`.
- `src/anime365_cli/watchability.py` — Release matrix, `--coverage`, track ranking/fallback, IINA/mpv playback, `frames`/`clip`.
- `src/anime365_cli/subtitles.py` — Public `.ass`/`.vtt` fetch/clean, `subs audit`, FTS5 indexing, AniSkip, AnkiConnect.
- `src/anime365_cli/skill_cmd.py` + `skills/anime365/SKILL.md` — Bundled skill (single source of truth; synced to `~/.agents/skills/anime365` via `anime365 skill install`).
- `tests/fixtures/` — Recorded real API contract payloads; `tests/test_smoke_live.py` — `@pytest.mark.live` read-only smoke suite.

## Commands

Run `just --list` for all recipes. Key gates:

- `just check` — `uv lock --check`, `ruff format --check`, `ruff check`, `ty check src tests`, offline `pytest`, wheel verification (matches CI; enforced by `.git/hooks/pre-push` via `just install-hooks`).
- `just smoke` — read-only live API + local tool + copied-DB integrity smoke tests.
- `just sync-global` — upgrade global `uv tool` from PyPI and sync bundled `SKILL.md`.

## Pre-Ship Gate (Mandatory)

Do not commit, push, or merge a release until every gate is satisfied:

1. `just check` exits 0.
2. `just smoke` exits 0 whenever changes touch API clients, SQLite, subtitles, or media/player integration.
3. Spawn a fresh-context review subagent on `git diff` against [`CODING_STANDARDS.md`](CODING_STANDARDS.md), resolve all reported defects, and pick the Conventional Commit prefix using its §6 classification.
4. After merging the `release-please` PR and verifying Release + PyPI succeeded, run `just sync-global` so local `anime365` and `SKILL.md` stay in sync.
