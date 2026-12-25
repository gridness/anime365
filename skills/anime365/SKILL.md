---
name: anime365
description: Query and control Anime365 (Smotret-Anime) and AniList via the `anime365` CLI: search anime, get Russian/English/Japanese dub/fansub/BD watch links, launch IINA/mpv, inspect or 2-way sync AniList and Anime365 watchlists, fetch public subtitles, run offline FTS5 quote search, extract audio clips or stream URLs for ffmpeg, triage backlogs/ongoing releases, audit missing sequels, or mine Anki cards.
compatibility: macOS/Linux with the `anime365` CLI installed (`uv tool install`).
metadata:
  version: "0.1.3" # x-release-please-version
---

# anime365 CLI

Headless, AI-first CLI combining AniList (metadata, watchlists, relations, schedules, stats) and Anime365 (Russian/English/Japanese dubs & fansubs, Blu-ray availability, public `.ass`/`.vtt` subtitles, Personal List API, and IINA/mpv playback).

## Contract

- **Output:** compact JSON on `stdout` by default (pipe directly into `jq`/`python3`). Use `--text` for human-readable output, `--pretty` for indented JSON.
- **Errors:** structured JSON on `stderr` with semantic exit codes: `2` usage/validation (fix flags, do not retry), `3` not found, `4` auth required (`anime365 auth anilist|anime365`), `5` rate-limit/network (safe to retry).
- **Discovery:** run `anime365 <cmd> --help` for full flags or `anime365 schema` for machine-readable command definitions.

## Routing

| Goal | Command |
|---|---|
| Find anime + IDs + your AniList status | `anime365 search "<query>"` |
| Anime profile + short-OVA/ep1 `watch_urls` | `anime365 show "<query>"` (or `--a365 ID` / `--al ID`) |
| All dubs/subs/BD & `watch_url` for one episode | `anime365 show --a365 ID --ep N [--type subRu\|voiceRu\|raw]` |
| Launch IINA / mpv / browser (with auto subs + 1080p fallback) | `anime365 play --a365 ID --ep N --player iina [--type raw\|subRu]` |
| Raw stream URL for `ffmpeg` frames/audio (0 tokens of hex!) | `anime365 stream-url --a365 ID --ep N --lowest` |
| Cut a short MP3 clip for spoken dialogue check | `anime365 clip --a365 ID --ep N --at MM:SS --duration 10` |
| Public subtitles (compact `mm:ss [idx] text`, optional dual-sub) | `anime365 subs get --a365 ID --ep N --lang subEn [--author Crunchyroll]` |
| Index public subtitles into local SQLite FTS5 | `anime365 subs index --a365 ID --lang subEn --ep-start 1 --episodes 10 [--all-translations]` |
| Instant offline FTS5 quote search (~70 ms) | `anime365 subs quotes '"phrase"' [--a365 ID] [--completed]` |
| Backlog difficulty / Anki `i+1` ranking | `anime365 subs difficulty --rank-list PLANNING --lang subJa` |
| Watchlist diff (AniList vs Anime365) | `anime365 lists --source merged --summary` (or `--diff --diff-kind ...`) |
| 3-way merge sync (preview first!) | `anime365 sync --dry-run` → `anime365 sync --apply` |
| Update/delete one show on AniList & Anime365 | `anime365 update --a365 ID --status ... --progress N [--dry-run]` |
| Watchable backlog / ongoing radar / missing sequels | `anime365 plan watchable \| radar \| audit` |
| Studio/BD preferences / Anki mining / catalog refresh | `anime365 prefs`, `anime365 anki mine`, `anime365 index refresh` |

## Operational Rules

1. **Skip preemptive `status`:** call `anime365 status` only after exit code `4` or if `search` reports `catalog_index.indexed == 0` (then run `anime365 index refresh`).
2. **Watch links:** take `watch_url` from `anime365 show`; invoke `play` only when actually launching IINA/mpv/browser.
3. **Never dump signed stream URLs into context:** when extracting video frames or inspecting media with `ffmpeg`, pass `$(anime365 stream-url --a365 ID --ep N --lowest)` directly inside the shell command.
4. **Filter large outputs in-shell:** pipe `anime365 lists` / `subs get` / `plan` through `jq` or `python3` in the same command so only the answer enters context.
5. **Preview mutations:** run `--dry-run` first before `sync --apply`, `update --delete`, or `anki mine`.
6. **Subtitles are 100% public:** `subs get`, `subs index`, `subs quotes`, and `subs difficulty` require zero Anime365 subscription or auth. Use `--all-translations` on single-show `subs index` when exact phrasing varies across fansubs vs Crunchyroll.

## Recipes

```sh
# 1. Watch link for Russian subtitles in 1 shell command
anime365 show "Aki Sora" --ep 1 --type subRu | jq -r '.groups.subRu[0].watch_url'

# 2. Launch IINA with automatic 1080p fallback (skips fake-1080p/360p embeds)
anime365 play "Nukitashi" --ep 5 --type raw --player iina

# 3. Full AniList <-> Anime365 diff summary + grouped counts
anime365 lists --source merged --summary

# 4. Offline quote hunt across official + fansub tracks
anime365 subs index --a365 571 --lang subEn --episodes 5 --all-translations \
  && anime365 subs quotes '"fired up"' --a365 571

# 5. Extract video frames for a silent scene without putting stream URLs in context
URL="$(anime365 stream-url --a365 571 --ep 4 --lowest)" \
  && ffmpeg -y -loglevel error -ss 22:05 -i "$URL" -t 20 -vf fps=1,scale=480:-1 /tmp/ep4_%02d.jpg
```
