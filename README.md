# anime365-mcp

Unified **Anime365 (Smotret-Anime)** + **AniList** MCP server, headless bidirectional 3-way sync daemon, and public subtitle/immersion toolkit built with **Python 3.15**, **uv**, and **FastMCP**.

## Highlights

- **19 task-oriented MCP tools** across AniList GraphQL v2 and Anime365 OpenAPI 3.0.3 (`smotret-anime.{app,co,org}`).
- **Headless 2-way 3-way-merge sync** between Anime365's Personal List REST API (`/api/me/anime-list`) and AniList (`MediaListCollection` / `SaveMediaListEntry`) — unlocks automatic AniList sync for **Apple TV (`Ichime`)**, **Safari**, **Jellyfin/Emby (`anime365-sidecar`)**, and **Frame Player 2**, with **zero Anime365 paid subscription required**.
- **Public subtitle & immersion engine** powered by `pysubs2` + local SQLite **FTS5**: fetches public `.ass`/`.vtt` (`subJa`, `subEn`, `subRu`) anonymously, pairs dual-language dialogue aligned on BD/TV releases, ranks your AniList `PLANNING` backlog for Anki `i+1` comprehension via `AnkiConnect`, searches quotes offline across completed shows, and mines Anki cards.
- **Watchability & Release Radar**: cross-joins AniList tags/scores/relations with real Anime365 dub/fansub/Blu-ray coverage, empirical studio release lag ETAs, and missing-sequel audits.
- **API-safe by construction**: adaptive `aiolimiter` throttling respecting AniList's `X-RateLimit-Limit` (including degraded `30 req/min`), local incremental catalog ID mirror (`afterId`), `Fribb/anime-lists` + split-entry overrides, `http2=False` + `follow_redirects=False` token guard, and OS Keychain storage (`keyring`).

## Install

```bash
uv tool install git+https://github.com/gridness/anime365-mcp
```

Update later:

```bash
uv tool upgrade anime365-mcp
```

## Authentication (Optional for Public Tools, Stored in OS Keychain)

Most read, search, watchability, subtitle, quote-search, and franchise-audit tools work **without an Anime365 subscription** (and even with just a public AniList username).

```bash
# 1. AniList OAuth (Implicit Grant -> local loopback http://127.0.0.1:47365/callback)
anime365-mcp auth anilist

# Or read-only public AniList username (no OAuth):
anime365-mcp auth anilist --username your_anilist_name

# 2. Anime365 (free account unlocks /api/me/anime-list & 2-way sync; premium adds streams)
anime365-mcp auth anime365
# Or with email/password:
anime365-mcp auth anime365 --email you@example.com

# Check token health, JWT expiry, mirror & SQLite cache:
anime365-mcp auth status
```

Environment variable overrides (for headless/CI use): `ANIME365_ACCESS_TOKEN`, `ANILIST_ACCESS_TOKEN`, `ANILIST_USERNAME`, `ANIME365_APP_ID`, `ANILIST_CLIENT_ID`, `ANIME365_MIRRORS`, `ANKICONNECT_URL`, `ANIME365_MCP_DATA_DIR`.

## MCP Client Configuration (Antigravity / Claude / Codex)

Add to `~/.gemini/config/mcp_config.json` (or your MCP client config):

```json
{
  "mcpServers": {
    "anime365": {
      "command": "/Users/<you>/.local/bin/anime365-mcp"
    }
  }
}
```

Or run over Streamable HTTP:

```bash
anime365-mcp serve --transport http --host 127.0.0.1 --port 8765
```

## Headless 2-Way Sync Daemon (macOS `launchd`)

```bash
# Preview diffs first (no writes):
anime365-mcp sync --dry-run --refresh-index

# Install background launchd agent syncing every 10 minutes:
anime365-mcp launchd install --interval 600
anime365-mcp launchd status
```

## MCP Tools (19)

| Category | Tool | Description |
| :--- | :--- | :--- |
| **Setup** | `status` | Auth health, AniList JWT expiry countdown, rate-limit budget, SQLite cache stats |
| | `refresh_catalog_index` | Incrementally mirror Anime365 ~30k series IDs (`afterId`) + `Fribb/anime-lists` |
| **Discovery** | `search_anime` | Unified search across AniList & Anime365 with resolved cross-platform IDs |
| | `get_anime` | Full profile: AniList metadata/tags/relations/recs + Anime365 episodes/BD coverage + list states |
| | `get_episode_releases` | Grouped dubs/fansubs/subJa, BD/TV, resolution, public `.ass`/`.vtt` URLs, AniSkip OP/ED |
| **Lists & Sync** | `get_my_lists` | AniList lists, Anime365 My List, `/api/me/watch-next`, or merged side-by-side diff |
| | `update_watch_progress` | Atomic update/delete across both AniList (`scoreRaw`) and Anime365 |
| | `manage_studio_preferences` | Global & per-show preferred dub/fansub studio, quality (`bd`), and min resolution |
| | `sync_lists` | 3-way merge bidirectional sync with `dry_run` preview and conflict policies |
| **Planners** | `find_watchable` | Cross-join AniList `PLANNING`/`CURRENT` (tags/score/eps) with real Anime365 dub/BD/binge readiness |
| | `release_radar` | 3-stage ongoing pipeline (`JP Aired → RAW/EN → Preferred Studio`), studio lag ETAs, recent drops, BD alerts |
| | `audit_franchise` | Walk AniList `relations` on watched shows to find missing sequels/movies/OVAs + Anime365 availability |
| | `get_watch_stats` | AniList personal statistics (genres, tags, studios, hours, score curve) + local preferences |
| **Subtitles & Anki** | `get_episode_subtitles` | Fetch & clean public `.ass`/`.vtt` (`pysubs2`), dual-sub pairing, timestamp/line windowing |
| | `index_subtitles` | Batch-index public subtitles from shows or AniList lists into local SQLite FTS5 |
| | `search_quotes` | Instant offline SQLite FTS5 quote search (filterable by language or `COMPLETED` shows) |
| | `analyze_immersion_difficulty` | Measure `subJa`/`subEn` difficulty or rank AniList `PLANNING` for Anki `i+1` (~92% known) |
| | `mine_anki_card` | Push sentence-mining card (+ optional `ffmpeg` audio/frame) to local `AnkiConnect` |
| **Playback** | `resolve_stream_or_play` | Watch URL, public subs, AniSkip, multipart `stream[].urls`, and safe IINA/mpv/browser launch |

## Development

```bash
just sync
just check   # ruff + pytest
just build
```

## License

[KPLNC-1.0](LICENSE) (`LicenseRef-KPLNC-1.0`).
