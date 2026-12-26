---
name: anime365
description: Query and control Anime365 (Smotret-Anime) and AniList via the `anime365` CLI: search anime, get Russian/English/Japanese dub/fansub/BD watch links, launch IINA/mpv, inspect or 2-way sync/prune AniList and Anime365 watchlists, fetch public subtitles, give spoiler-free episode recaps from dialogue, audit subtitle coverage/quality across fansub groups, run offline FTS5 quote search, capture timestamped video contact sheets/stills or audio clips without leaking stream URLs, triage backlogs/ongoing releases, audit missing sequels, or mine Anki cards.
compatibility: macOS/Linux with the `anime365` CLI installed (`uv tool install`).
metadata:
  version: "0.2.5" # x-release-please-version
---

# anime365 CLI

Headless, AI-first CLI combining AniList (metadata, watchlists, relations, schedules, stats) and Anime365 (Russian/English/Japanese dubs & fansubs, Blu-ray availability, public `.ass`/`.vtt` subtitles, Personal List API, and IINA/mpv playback).

## Contract

- **Output:** compact JSON on `stdout` by default (pipe directly into `jq`/`python3`). Use `--text` for concise human-readable text on query/action commands, `--pretty` for indented JSON.
- **Standalone `--tid`:** `play`, `stream-url`, `clip`, `frames`, `subs get`, and `subs audit` (`--tids`) accept a translation ID without `query`, `--a365`, or `--ep`.
- **Errors:** structured JSON on `stderr` with semantic exit codes: `2` usage/validation (fix flags, do not retry), `3` not found, `4` auth required (`anime365 auth anilist|anime365`), `5` rate-limit/network (safe to retry).
- **Discovery:** run `anime365 <cmd> --help` for full flags or `anime365 schema --command "<cmd>"`.

## Routing

| Goal | Command |
|---|---|
| Find anime + IDs + your AniList status | `anime365 search "<query>"` |
| Anime profile + short-OVA/ep1 `watch_urls` | `anime365 show "<query>"` (or `--a365 ID` / `--al ID`) |
| Dubs/subs/BD & `watch_url` for one episode | `anime365 show --a365 ID --ep N --type subRu\|voiceRu\|raw [--text]` |
| Per-author episode coverage, ranges & sample `tid`s | `anime365 show --a365 ID --coverage [--type subRu] [--full-scan] [--text]` |
| Resolve preferred `watch_url` (applies `prefs`) or launch IINA/mpv/browser | `anime365 play "<query>" --ep N --player none\|iina\|mpv\|browser [--type T] [--streams summary]` |
| Tiled JPEG contact sheet (30s in 1 image, 0 URLs) | `anime365 frames --a365 ID --ep N --at MM:SS --duration 30 [--fps 1]` (or `--tid ID`) |
| Single high-res still frame at exact timestamp | `anime365 frames --a365 ID --ep N --at MM:SS --single [-o out.png]` (or `--tid ID`) |
| Cut a short MP3 clip for spoken dialogue check | `anime365 clip --a365 ID --ep N --at MM:SS --duration 10 [-o out.mp3]` (or `--tid ID`) |
| Raw stream URL for custom `ffmpeg` pipelines (0 hex tokens) | `anime365 stream-url --a365 ID --ep N --lowest` (or `--tid ID`) |
| Public subtitles (all lines, windowed, dual-sub, or cached file path) | `anime365 subs get --a365 ID --ep N --lang subEn [--all \| --path-only \| --tid ID]` |
| Audit/compare all subtitle tracks on an episode (gaps, signs, ads, dupes, aligned samples) | `anime365 subs audit --a365 ID --ep N --lang subRu [--ref-lang subEn\|subJa\|none] [--tids ID1,ID2]` |
| Spoiler-free episode recap grounded in actual dialogue | `anime365 subs get "<query>" --ep N --lang subEn --all --text` |
| Index public subtitles into local SQLite FTS5 | `anime365 subs index --a365 ID --lang subEn --ep-start 1 --episodes 10 [--all-translations]` |
| Instant offline FTS5 quote search (~70 ms) | `anime365 subs quotes '"phrase"' [--a365 ID] [--completed]` |
| Backlog difficulty / Anki `i+1` ranking | `anime365 subs difficulty --rank-list PLANNING --lang subJa` |
| Watchlist inspect / full list / diff summary | `anime365 lists --source merged --summary` (or `--source anilist --all` / `--diff --diff-kind ...`) |
| 3-way merge sync or one-way prune (preview first!) | `anime365 sync --dry-run` → `--apply` (`--direction anilist_to_a365 --prune` to delete orphans) |
| Update or delete one or many shows in one call | `anime365 update --a365 ID[,ID2,...] --status ... [--delete] [--dry-run]` |
| Watchable backlog / ongoing radar / missing sequels | `anime365 plan watchable \| radar \| audit` |
| Studio/BD preferences (`SCOPE`: `global\|a365:<id>\|al:<id>`) | `anime365 prefs list [--a365 ID\|--al ID\|--scope S] [--text]`, `anime365 prefs set SCOPE [--ep SPEC] [--type T] [--author A] [--quality bd\|tv\|dvd] [--min-height H]`, `anime365 prefs get\|delete SCOPE [--ep SPEC]` |
| Anki sentence mining / catalog index refresh | `anime365 anki mine --tid ID [--line N\|--at MM:SS] [--dry-run]`, `anime365 index refresh` |

## Output JSON Shapes

- `search`: `{anilist: {items: [{anilist_id, mal_id, series_id, title_romaji, format, episodes, my_list}]}, anime365: {items: [{series_id, anilist_id, title_romaji, title_ru, type, episodes, url}]}}` (no top-level `.results`).
- `show` (profile): `{ids: {anilist_id, mal_id, series_id}, anilist?: {id, title, format, episodes, my_list_entry, relations}, anime365?: {series_id, titles, total_episodes, main_episodes_available, episodes: [{episode_id, episode_number, title, type, watch_urls?}], release_summary}, studio_preference, episode_preferences?}`.
- `show --ep N`: `{series_id, episode_number, types_available, group_totals, groups: {subRu: [{id, q, h, dur?, authors, watch_url}], ...}, aniskip: [...]}`.
- `show --coverage`: `{series_id, total_episodes, sampled, authors: [{type, authors, episodes_covered, coverage_pct, ranges, qualities, max_height, sample_tids}]}`.
- `play`: `{series_id, episode_id, episode_number, translation: {translation_id, type, quality_type, height, duration_s?, authors, watch_url, public_ass_url, public_vtt_url}, stream: {embed_url, available_heights?, streams?}|null, stream_error, aniskip, playback: {player, launched, pref_scope?, pref_fallback?, fallback_from?}}`.
- `stream-url --json`: `{url, urls, height, multipart, segment_count, series_id, episode_number, translation_id, type, quality_type, authors}` (includes signed `.url`/`.urls[]`; use `play --player none --streams summary` when you only need real heights).
- `prefs list`: `{preferences: [{scope_key, translation_type, author_pattern, quality_type, min_height, updated_at}]}`.
- `subs get`: `{series_id, episode_number, primary: {translation_id, lang, quality_type, authors, raw_path}, window: {start_line, end_line, total_lines, has_more}, lines_text: "MM:SS [idx] text\n..."}` (default `--format compact` uses `.lines_text` string, **not** `.lines[]`; pass `--format json` for `.lines[]`, `--all` for full episode, `--path-only` for bare `.ass`/`.vtt` path).
- `subs audit`: `{series_id, episode_number, lang, reference: {translation_id, lang, authors, dialogue_lines}|null, tracks_total, tracks_audited, tracks: [{translation_id, authors, quality_type, height, status, dialogue_lines, sign_lines, styles_count, first_ts, last_ts, duration_s, max_gap_s, large_gaps: [{start, end, duration_s}], ad_hits, ad_samples, duplicate_of, similarity_pct}], samples: [{ts, ref?, tracks: {"<tid>": "line"|"=orig_tid"|null}}]}`.
- `subs quotes`: `{total, series: {"<sid>": {title}}, translations: {"<tid>": {ep, lang, q, authors}}, matches: ["tr:<tid> ep<N> MM:SS [idx] text"]}`.
- `lists`: `{source, total, has_more, summary?, items: [...]}` (pass `--all` instead of writing `offset` loops).
- `frames` / `clip`: `{mode?, path, bytes, series_id, episode_number, translation_id, start_time, grid?, timestamps?}` (output flag accepts `-o`, `--output`, or `--out`).

## Operational Rules

1. **Skip preemptive `status`:** call `anime365 status` only after exit code `4` or if `search` reports `catalog_index.indexed == 0` (then run `anime365 index refresh`).
2. **Watch links & prefs:** resolve a single preferred `watch_url` in 1 call via `anime365 play "<query>" --ep N --player none` (applies saved `prefs` automatically); use `anime365 show --ep N --type <type>` when listing or comparing tracks (pass `--type` or `--text` to keep output compact). Pass `--player iina|mpv|browser` only when launching playback.
3. **Keep media & stream URLs compact:** scan scenes with `anime365 frames --at MM:SS --duration 30` (1 tiled JPEG + `timestamps[]`), cut spoken audio with `anime365 clip` only when dialogue must be verified, grab a crisp still with `anime365 frames --at MM:SS --single`, and inspect real embed resolutions safely with `anime365 play --player none --streams summary`. For custom `ffmpeg`, pass `$(anime365 stream-url --a365 ID --ep N --lowest)` inline in shell.
4. **Use built-in audit, filter, path, and batch flags:** prefer `prefs list --a365 ID` (or `--text`) over unfiltered dumps, `subs audit` for track comparison, `subs get --tid ID --path-only` (or `.primary.raw_path`) for raw `.ass`/`.vtt` paths, `lists --all` / `subs get --all` for full output, `update --a365 ID1,ID2,...` for bulk edits, and `sync --direction anilist_to_a365 --prune` for orphan cleanup.
5. **Scope multi-show subtitle audits:** start with `show --coverage --type subRu`, then run `anime365 subs audit --a365 ID --ep N --lang subRu` on **1–2 representative episodes per show** (extract audio/video only if aligned samples are tied on 1–2 lines). When delegating to parallel subagents, pass an explicit cap: `subs audit` text-only, max 2 episodes per show, return concise verdict immediately.
6. **Spoiler-free recaps:** for "what happened in episode N" questions, read `anime365 subs get "<show>" --ep N --lang subEn --all --text` instead of searching wikis that leak later-episode spoilers.
7. **Preview mutations:** always run `--dry-run` first before `sync --apply`, `sync --prune --apply`, `update --delete`, or `anki mine`.
8. **Subtitles are 100% public:** `subs get`, `subs audit`, `subs index`, `subs quotes`, and `subs difficulty` require zero Anime365 subscription or auth. Use `--all-translations` on single-show `subs index` when phrasing varies across fansubs vs Crunchyroll.

## Recipes

```sh
# 1. Preferred watch link in 1 shell command (applies saved prefs automatically)
anime365 play "Tengen Toppa Gurren Lagann" --ep 1 --type subRu --player none | jq -r '.translation.watch_url'

# 2. Per-author RU subtitle coverage + one-shot episode subtitle audit
anime365 show --a365 30071 --coverage --type subRu --text
anime365 subs audit --a365 30071 --ep 1 --lang subRu --ref-lang subEn

# 3. Scan a 30s scene with 1 JPEG contact sheet, then grab crisp single frame
anime365 frames --a365 2336 --ep 1 --at 02:30 --duration 30
anime365 frames --a365 2336 --ep 1 --at 02:41 --single -o /tmp/simon.png

# 4. Full AniList list or one-way AniList -> Anime365 prune (preview first!)
anime365 lists --source anilist --status PLANNING --all
anime365 sync --direction anilist_to_a365 --prune --dry-run

# 5. Batch delete/update multiple shows in one process
anime365 update --a365 4774,7252,7398 --delete --target anime365 --dry-run

# 6. Offline quote hunt across official + fansub tracks
anime365 subs index --a365 571 --lang subEn --episodes 5 --all-translations \
  && anime365 subs quotes '"fired up"' --a365 571
```
