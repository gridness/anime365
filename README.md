# anime365

AI-first **Anime365 (Smotret-Anime)** + **AniList** CLI, headless 2-way 3-way-merge sync daemon, and public subtitle/immersion toolkit built with **Python 3.15**, **Typer**, **platformdirs**, and **uv**.

## Highlights

- **AI-first contract:** compact JSON on `stdout` by default (ready for `jq`/`python3` pipes), `--text` for humans, `--pretty` for indented JSON, structured JSON errors on `stderr` with semantic exit codes (`2` usage, `3` not found, `4` auth, `5` rate-limit/network), and `anime365 schema` introspection.
- **Bundled Agent Skill:** ships `skills/anime365/SKILL.md` directly inside the wheel — install into Antigravity (`~/.agents/skills`), Claude (`~/.claude/skills`), or Codex (`~/.codex/skills`) via `anime365 skill install`.
- **Headless 2-way 3-way-merge sync:** syncs Anime365's Personal List API (`/api/me/anime-list`) and AniList (`MediaListCollection` / `SaveMediaListEntry`) with **zero Anime365 paid subscription required**.
- **Public subtitle & immersion engine:** `pysubs2` + local SQLite **FTS5** (instant offline `anime365 subs quotes` in ~60 ms), dual-sub pairing, Anki `i+1` backlog ranking, and `AnkiConnect` sentence mining.
- **Composable media workflows:** `anime365 play` auto-falls back past fake-1080p/360p embeds and launches IINA/mpv/browser; `anime365 stream-url` prints bare signed URLs for `ffmpeg` frame/audio pipelines without dumping tokens into LLM context; `anime365 clip` cuts short MP3s directly.
- **OS-native storage:** uses `platformdirs` (`~/Library/Application Support/anime365`, `~/Library/Caches/anime365`, `~/Library/Logs/anime365` on macOS) and OS Keychain (`keyring`).

## Install

```bash
# Latest GitHub Release wheel (recommended) or directly from Git:
uv tool install git+https://github.com/gridness/anime365

# Install the bundled Agent Skill (Antigravity / Claude / Codex):
anime365 skill install
anime365 skill status --text
```

Upgrade later:

```bash
uv tool upgrade anime365-cli
anime365 skill install
```

## Authentication (Optional for Public Commands, Stored in OS Keychain)

Search, profiles, episode releases, watchability, public subtitles, offline quote search, and franchise audits work **without an Anime365 paid subscription** (and even with just a public AniList username).

```bash
# 1. AniList OAuth (local loopback http://127.0.0.1:47365/callback)
anime365 auth anilist
# Or public AniList username (read-only):
anime365 auth anilist --username your_anilist_name

# 2. Anime365 (free account unlocks /api/me/anime-list & 2-way sync; premium adds streams)
anime365 auth anime365

# Check auth health, JWT expiry, active mirror, and local SQLite cache:
anime365 status --text
```

Environment overrides: `ANIME365_ACCESS_TOKEN`, `ANILIST_ACCESS_TOKEN`, `ANILIST_USERNAME`, `ANIME365_APP_ID`, `ANILIST_CLIENT_ID`, `ANIME365_MIRRORS`, `ANKICONNECT_URL`, `ANIME365_DATA_DIR`, `ANIME365_CACHE_DIR`, `ANIME365_LOG_DIR`.

## Commands

| Command | Purpose |
| :--- | :--- |
| `anime365 search "<query>"` | Unified search across AniList & Anime365 with resolved IDs and personal status |
| `anime365 show "<query>" [--ep N]` | Full anime profile, or grouped dubs/fansubs/BD/`watch_url`/AniSkip for one episode |
| `anime365 play "<query>" --ep N --player iina` | Resolve best stream/subs (with 1080p fallback) and launch IINA, mpv, or browser |
| `anime365 stream-url --a365 ID --ep N --lowest` | Print bare signed stream URL(s) for `ffmpeg` / shell pipelines |
| `anime365 clip --a365 ID --ep N --at MM:SS` | Extract a short MP3 dialogue clip via `ffmpeg` |
| `anime365 lists --source merged --summary` | Inspect AniList, Anime365, `watch_next`, grouped sync diffs, or `--stats` |
| `anime365 sync --dry-run \| --apply` | 3-way merge bidirectional sync (dry-run by default) |
| `anime365 update --a365 ID --status ...` | Atomically update/delete one anime across both platforms (`--notes-file -` supported) |
| `anime365 subs get \| index \| quotes \| difficulty` | Public `.ass`/`.vtt` dialogue, FTS5 indexing, ~60 ms offline quote search, Anki `i+1` ranking |
| `anime365 plan watchable \| radar \| audit` | Backlog watchability, 3-stage ongoing radar with studio ETAs, missing-sequel audit |
| `anime365 prefs list \| get \| set \| delete` | Global and per-show preferred dub/fansub studio, quality (`bd`), and min height |
| `anime365 anki mine --tid ID --at MM:SS` | Push sentence-mining card (+ optional audio/frame) to `AnkiConnect` |
| `anime365 index refresh` | Incrementally mirror Anime365 catalog IDs (`afterId`) + `Fribb/anime-lists` |
| `anime365 skill status \| install \| uninstall \| print` | Manage the bundled `SKILL.md` across agent homes |
| `anime365 schema [--command NAME]` | Emit machine-readable CLI schema and exit codes |
| `anime365 daemon` / `anime365 launchd install` | Continuous headless 2-way sync loop / macOS `launchd` LaunchAgent |

## Exit Codes

| Code | Meaning |
| :--- | :--- |
| `0` | Success |
| `1` | General / upstream API error |
| `2` | Usage or validation error (do not retry) |
| `3` | Resource not found (do not retry) |
| `4` | Missing or rejected credentials (`anime365 auth ...`) |
| `5` | Rate-limited or transient network error (retry with backoff) |

## Development

```bash
just sync
just check   # ruff + pytest
just build
```

## License

[KPLNC-1.0](LICENSE) (`LicenseRef-KPLNC-1.0`).
