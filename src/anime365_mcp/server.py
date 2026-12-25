# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""FastMCP server exposing unified Anime365 + AniList tools."""

from __future__ import annotations

import asyncio
import re
from typing import Annotated, Any, Literal

from anime365.errors import Anime365Error, Anime365NetworkError
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

from anime365_mcp import __version__
from anime365_mcp.anilist_client import AniListError
from anime365_mcp.anime365_client import parse_main_episode_int
from anime365_mcp.config import inspect_jwt_expiry
from anime365_mcp.runtime import AppContext
from anime365_mcp.subtitles import format_ms
from anime365_mcp.sync_engine import ConflictPolicy, _status_equivalent, al_score_to_a365

_STUDIO_SCOPE_RE = re.compile(r"^(?:global|(?:al|a365):\d+)$")

INSTRUCTIONS = """\
Unified MCP server combining AniList (metadata, watchlists, relations, schedules, stats)
with Anime365 / Smotret-Anime (Russian/English/Japanese fansubs & dubs, Blu-ray quality
availability, public .ass/.vtt subtitles, late-2026 Personal List REST API, and playback).

Recommended workflow:
1. Call `status` first if unsure about auth, tokens, or local catalog index readiness.
   Call `refresh_catalog_index` once (fast ~30-request incremental mirror) to make all
   AniList <-> Anime365 ID joins instant O(1) in local SQLite.
2. Discovery & triage:
   - `search_anime` finds titles across AniList and/or Anime365 with unified IDs.
   - `get_anime` returns full metadata, relations, release coverage, and your list state.
   - `get_episode_releases` lists every dub/sub studio, BD/TV quality, and AniSkip OP/ED.
   - `find_watchable` answers "what from my AniList Planning/Watching is watchable right now
     in my preferred dub/sub/BD quality?".
   - `release_radar` shows 3-stage ongoing status (JP Aired -> RAW/EN -> Preferred Studio),
     empirical studio release delay ETAs, recent drops, and BD upgrades.
   - `audit_franchise` finds released sequels/movies/OVAs of shows you liked that you forgot
     to add to your list.
3. Lists & bidirectional sync:
   - `get_my_lists` reads AniList, Anime365 My List, `/api/me/watch-next`, or a merged diff.
   - `update_watch_progress` atomically updates progress, status, score (0..100), or notes
     on BOTH AniList and Anime365 (preserving AniList REPEATING & sub-10 scores).
   - `sync_lists` performs 3-way merge sync between Anime365 and AniList (preview with
     `dry_run=True` first when resolving conflicts).
   - `manage_studio_preferences` stores per-show or global dub/fansub/BD preferences.
4. Subtitles, quotes & language immersion (100% public on Anime365, zero subscription needed):
   - `get_episode_subtitles` fetches cleaned dialogue (`subJa`/`subEn`/`subRu`), optionally
     aligned as dual subtitles (`primary_lang` + `secondary_lang`), windowed by timestamp/line.
   - `index_subtitles` caches subtitles for shows or your AniList lists into local SQLite FTS5.
   - `search_quotes` searches indexed dialogue offline across your watched anime.
   - `analyze_immersion_difficulty` scores episode difficulty or ranks your AniList Planning
     backlog against your local Anki known words (i+1 sweet spot).
   - `mine_anki_card` creates an Anki sentence-mining card via AnkiConnect.
5. Playback:
   - `resolve_stream_or_play` returns watch URLs, public subs, AniSkip chapters, premium
     stream URLs (preserving multipart segment order), and can launch IINA/mpv/browser.
"""


def _wrap_error(exc: Exception) -> ToolError:
    if isinstance(
        exc, (Anime365Error, Anime365NetworkError, AniListError, ValueError, RuntimeError)
    ):
        return ToolError(str(exc))
    return ToolError(f"{type(exc).__name__}: {exc}")


def create_server(ctx: AppContext | None = None) -> FastMCP:
    """Create and configure the Anime365 + AniList FastMCP server."""
    app = ctx or AppContext()
    mcp = FastMCP(
        name="anime365-mcp",
        instructions=INSTRUCTIONS,
        version=__version__,
    )

    # =========================================================================
    # 1. SETUP, STATUS & CATALOG INDEX
    # =========================================================================

    @mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
    async def status() -> dict[str, Any]:
        """Inspect AniList & Anime365 authentication, token expiry, rate limits, and SQLite cache.

        Use this first when troubleshooting auth/sync issues or checking whether the local
        Anime365 catalog index and subtitle FTS5 corpus are populated.
        """
        try:
            await app.ensure_ready()
            al_token = app.settings.get_anilist_token()
            al_jwt = inspect_jwt_expiry(al_token)
            al_info: dict[str, Any] = {
                "authenticated": bool(al_token),
                "configured_username": app.settings.get_anilist_username(),
                "token": al_jwt,
                "rate_limit": app.anilist.rate_limit_status(),
            }
            if al_token:
                try:
                    viewer = await app.anilist.get_viewer(force_refresh=True)
                    al_info["viewer"] = {
                        "id": viewer.get("id"),
                        "name": viewer.get("name"),
                        "score_format": (viewer.get("mediaListOptions") or {}).get("scoreFormat"),
                        "custom_lists": (
                            (viewer.get("mediaListOptions") or {}).get("animeList") or {}
                        ).get("customLists"),
                    }
                except Exception as exc:
                    al_info["viewer_error"] = str(exc)

            a365_info: dict[str, Any] = {
                "authenticated": app.a365.has_token,
                "active_mirror": app.a365.active_site_url,
                "app_id": app.settings.anime365_app_id,
            }
            if app.a365.has_token:
                try:
                    me = await app.a365.get_me()
                    a365_info["user"] = {
                        "id": me.id,
                        "name": me.name,
                        "is_premium": me.is_premium,
                        "premium_until": me.premium_until,
                    }
                except Exception as exc:
                    a365_info["user_error"] = str(exc)

            cache_stats = await app.store.get_stats()
            recent_sync = await app.store.get_recent_sync_audit(limit=5)
            return {
                "version": __version__,
                "anilist": al_info,
                "anime365": a365_info,
                "cache": cache_stats,
                "recent_sync_events": recent_sync,
            }
        except Exception as exc:
            raise _wrap_error(exc) from exc

    @mcp.tool(annotations={"readOnlyHint": False, "idempotentHint": True, "openWorldHint": True})
    async def refresh_catalog_index(
        force_full: Annotated[
            bool,
            Field(description="Re-scan Anime365 catalog from ID 0 instead of incremental afterId."),
        ] = False,
        include_fribb: Annotated[
            bool,
            Field(
                description=(
                    "Also refresh Fribb/anime-lists (TVDB/TMDB/AniDB/MAL/AniList mapping)."
                )
            ),
        ] = True,
    ) -> dict[str, Any]:
        """Incrementally mirror Anime365's series ID map into local SQLite for O(1) AniList joins.

        Needed because Anime365 returns `anilistId` in JSON (92-99% coverage) but silently
        ignores `?anilistId=` as a query filter. First full sync takes ~30 lightweight calls;
        subsequent incremental refreshes take 1 call.
        """
        try:
            await app.ensure_ready()
            catalog = await app.resolver.sync_catalog_index(force_full=force_full)
            fribb = (
                await app.resolver.refresh_fribb_map(force=force_full)
                if include_fribb
                else {"skipped": True}
            )
            return {"catalog": catalog, "fribb": fribb}
        except Exception as exc:
            raise _wrap_error(exc) from exc

    # =========================================================================
    # 2. DISCOVERY, DEEP PROFILE & EPISODE RELEASES
    # =========================================================================

    @mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
    async def search_anime(
        query: Annotated[
            str | None,
            Field(description="Title query (English, Romaji, Russian, or Japanese)."),
        ] = None,
        source: Annotated[
            Literal["both", "anilist", "anime365"],
            Field(description="Where to search (default: both)."),
        ] = "both",
        season: Annotated[
            Literal["WINTER", "SPRING", "SUMMER", "FALL", "AUTUMN"] | None,
            Field(description="Optional anime season filter."),
        ] = None,
        year: Annotated[int | None, Field(description="Optional release year (e.g. 2026).")] = None,
        media_status: Annotated[
            Literal["RELEASING", "FINISHED", "NOT_YET_RELEASED", "CANCELLED", "HIATUS"] | None,
            Field(description="Optional AniList airing status filter."),
        ] = None,
        media_format: Annotated[
            Literal["TV", "TV_SHORT", "MOVIE", "SPECIAL", "OVA", "ONA", "MUSIC"] | None,
            Field(description="Optional format filter."),
        ] = None,
        genres: Annotated[
            list[str] | None,
            Field(description="Optional AniList genres (e.g. ['Sci-Fi', 'Thriller'])."),
        ] = None,
        tags: Annotated[
            list[str] | None,
            Field(description="Optional AniList tags (e.g. ['Cyberpunk', 'Time Manipulation'])."),
        ] = None,
        min_score: Annotated[
            int | None, Field(ge=0, le=100, description="Minimum AniList averageScore (0-100).")
        ] = None,
        page: Annotated[int, Field(ge=1, description="Result page (1-based).")] = 1,
        limit: Annotated[int, Field(ge=1, le=50, description="Results per source (1-50).")] = 15,
    ) -> dict[str, Any]:
        """Search anime across AniList and/or Anime365 with unified cross-platform IDs.

        Use `get_anime` next to inspect full metadata, episodes, and release coverage for a
        chosen title. For filtering YOUR OWN backlog by dub/BD readiness, use `find_watchable`.
        """
        try:
            await app.ensure_ready()
            out: dict[str, Any] = {"source": source, "page": page}

            if source in {"both", "anilist"}:
                al_res = await app.anilist.search_media(
                    search=query,
                    season=season,
                    season_year=year,
                    status=media_status,
                    media_format=media_format,
                    genres=genres,
                    tags=tags,
                    min_score=min_score,
                    page=page,
                    per_page=limit,
                )
                al_media = al_res["media"]
                resolved_map = await app.resolver.resolve_many_anilist(
                    [(int(m["id"]), m.get("idMal")) for m in al_media]
                )
                al_items = []
                for m in al_media:
                    aid = int(m["id"])
                    r = resolved_map.get(aid)
                    al_items.append(
                        {
                            "anilist_id": aid,
                            "mal_id": m.get("idMal"),
                            "series_id": r.series_id if r else None,
                            "title_romaji": (m.get("title") or {}).get("romaji"),
                            "title_en": (m.get("title") or {}).get("english"),
                            "format": m.get("format"),
                            "status": m.get("status"),
                            "episodes": m.get("episodes"),
                            "season": m.get("season"),
                            "year": m.get("seasonYear"),
                            "average_score": m.get("averageScore"),
                            "genres": m.get("genres"),
                            "next_airing": m.get("nextAiringEpisode"),
                            "site_url": m.get("siteUrl"),
                        }
                    )
                out["anilist"] = {
                    "has_next_page": al_res["has_next_page"],
                    "count": len(al_items),
                    "items": al_items,
                }

            if source in {"both", "anime365"}:
                a365_type = (
                    media_format.lower()
                    if media_format in {"TV", "MOVIE", "OVA", "ONA", "SPECIAL"}
                    else None
                )
                is_airing: Literal[0, 1] | None = (
                    1
                    if media_status == "RELEASING"
                    else (0 if media_status == "FINISHED" else None)
                )
                series_list = await app.a365.search_series(
                    query=query,
                    year=year,
                    season=season.lower() if season else None,
                    series_type=a365_type,
                    is_airing=is_airing,
                    limit=limit,
                    offset=(page - 1) * limit,
                )
                a365_items = []
                for s in series_list:
                    a365_items.append(
                        {
                            "series_id": int(s.id),
                            "anilist_id": s.anilist_id,
                            "mal_id": s.my_anime_list_id,
                            "title_romaji": s.titles.romaji if s.titles else None,
                            "title_ru": s.titles.ru if s.titles else None,
                            "title_en": s.titles.en if s.titles else None,
                            "type": s.type,
                            "episodes": s.number_of_episodes,
                            "year": s.year,
                            "season": s.season,
                            "is_airing": bool(s.is_airing),
                            "mal_score": s.my_anime_list_score,
                            "url": s.url,
                        }
                    )
                a365_block: dict[str, Any] = {"count": len(a365_items), "items": a365_items}
                if season and year is None:
                    a365_block["note"] = (
                        "Anime365 requires `year` alongside `season` for season filtering; "
                        "season filter was skipped for Anime365."
                    )
                out["anime365"] = a365_block

            return out
        except Exception as exc:
            raise _wrap_error(exc) from exc

    @mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
    async def get_anime(
        anilist_id: Annotated[int | None, Field(description="AniList media ID.")] = None,
        series_id: Annotated[int | None, Field(description="Anime365 series ID.")] = None,
        mal_id: Annotated[int | None, Field(description="MyAnimeList ID.")] = None,
        query: Annotated[str | None, Field(description="Title query if IDs are unknown.")] = None,
        include_spoilers: Annotated[
            bool, Field(description="Include spoiler-flagged AniList tags (default: False).")
        ] = False,
        include_release_matrix: Annotated[
            bool,
            Field(
                description="Include cached Anime365 dub/sub/BD coverage summary across episodes."
            ),
        ] = True,
    ) -> dict[str, Any]:
        """Get a unified deep profile for one anime from both AniList and Anime365.

        Accepts any identifier (`anilist_id`, `series_id`, `mal_id`, or `query`). Returns
        AniList metadata/tags/relations/recommendations/schedule, Anime365 episodes & release
        matrix, both personal list states (when authenticated), and saved studio preference.
        For per-episode translation IDs and AniSkip chapters, call `get_episode_releases`.
        """
        try:
            await app.ensure_ready()
            resolved = await app.resolver.resolve(
                anilist_id=anilist_id, series_id=series_id, mal_id=mal_id, query=query
            )
            if not resolved.anilist_id and not resolved.series_id:
                raise ValueError("Could not resolve anime from the provided identifier or query.")

            result: dict[str, Any] = {"ids": resolved.to_dict()}

            if resolved.anilist_id:
                media = await app.anilist.get_media_details(media_id=resolved.anilist_id)
                if media:
                    tags = [
                        {"name": t["name"], "rank": t["rank"], "spoiler": t["isMediaSpoiler"]}
                        for t in (media.get("tags") or [])
                        if include_spoilers or not t.get("isMediaSpoiler")
                    ]
                    relations = [
                        {
                            "relation": e.get("relationType"),
                            "anilist_id": (e.get("node") or {}).get("id"),
                            "mal_id": (e.get("node") or {}).get("idMal"),
                            "format": (e.get("node") or {}).get("format"),
                            "status": (e.get("node") or {}).get("status"),
                            "episodes": (e.get("node") or {}).get("episodes"),
                            "year": (e.get("node") or {}).get("seasonYear"),
                            "title": ((e.get("node") or {}).get("title") or {}).get("romaji"),
                        }
                        for e in ((media.get("relations") or {}).get("edges") or [])
                        if (e.get("node") or {}).get("type") == "ANIME"
                    ]
                    recs = [
                        {
                            "rating": n.get("rating"),
                            "anilist_id": (n.get("mediaRecommendation") or {}).get("id"),
                            "title": ((n.get("mediaRecommendation") or {}).get("title") or {}).get(
                                "romaji"
                            ),
                            "score": (n.get("mediaRecommendation") or {}).get("averageScore"),
                        }
                        for n in ((media.get("recommendations") or {}).get("nodes") or [])
                        if n.get("mediaRecommendation")
                    ]
                    result["anilist"] = {
                        "id": media.get("id"),
                        "mal_id": media.get("idMal"),
                        "title": media.get("title"),
                        "format": media.get("format"),
                        "status": media.get("status"),
                        "episodes": media.get("episodes"),
                        "duration_min": media.get("duration"),
                        "season": media.get("season"),
                        "year": media.get("seasonYear"),
                        "average_score": media.get("averageScore"),
                        "popularity": media.get("popularity"),
                        "genres": media.get("genres"),
                        "studios": [
                            n["name"] for n in ((media.get("studios") or {}).get("nodes") or [])
                        ],
                        "tags": tags[:20],
                        "description": (media.get("description") or "")[:900],
                        "next_airing": media.get("nextAiringEpisode"),
                        "my_list_entry": media.get("mediaListEntry"),
                        "relations": relations,
                        "recommendations": recs,
                        "site_url": media.get("siteUrl"),
                    }

            if resolved.series_id:
                series = await app.a365.get_series_by_id(resolved.series_id)
                main_eps = [
                    {
                        "episode_id": int(e.id),
                        "episode_number": ep_num,
                        "title": e.episode_title,
                        "type": e.episode_type,
                    }
                    for e in (series.episodes or [])
                    if (ep_num := parse_main_episode_int(e)) is not None
                ]
                main_eps.sort(key=lambda x: x["episode_number"])
                a365_block: dict[str, Any] = {
                    "series_id": int(series.id),
                    "titles": series.titles.model_dump() if series.titles else None,
                    "type": series.type,
                    "year": series.year,
                    "season": series.season,
                    "is_airing": bool(series.is_airing),
                    "total_episodes": series.number_of_episodes,
                    "main_episodes_available": len(main_eps),
                    "episodes": main_eps[:50],
                    "episodes_truncated": len(main_eps) > 50,
                    "url": series.url,
                }
                if include_release_matrix:
                    matrix = await app.watchability.get_series_release_matrix(
                        resolved.series_id, series=series
                    )
                    a365_block["release_summary"] = {
                        "has_bd": matrix.get("has_bd"),
                        "bd_episodes_count": matrix.get("bd_episodes_count"),
                        "coverage_by_type": matrix.get("coverage_by_type"),
                        "top_studios": (matrix.get("top_studios") or [])[:12],
                    }
                if app.a365.has_token:
                    try:
                        entry = await app.a365.get_my_anime_list_entry(resolved.series_id)
                        a365_block["my_list_entry"] = (
                            entry.model_dump(mode="json") if entry else None
                        )
                    except Exception:
                        pass
                result["anime365"] = a365_block

            result["studio_preference"] = await app.store.resolve_studio_pref(
                anilist_id=resolved.anilist_id, series_id=resolved.series_id
            )
            return result
        except Exception as exc:
            raise _wrap_error(exc) from exc

    @mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
    async def get_episode_releases(
        episode_number: Annotated[int, Field(ge=1, description="Main episode number (1-based).")],
        anilist_id: Annotated[int | None, Field(description="AniList media ID.")] = None,
        series_id: Annotated[int | None, Field(description="Anime365 series ID.")] = None,
        mal_id: Annotated[int | None, Field(description="MyAnimeList ID.")] = None,
        query: Annotated[str | None, Field(description="Title query if IDs are unknown.")] = None,
        translation_type: Annotated[
            Literal["voiceRu", "subRu", "subEn", "subJa", "voiceEn", "voiceUk", "subUk", "raw"]
            | None,
            Field(description="Optional translation type filter."),
        ] = None,
        quality_type: Annotated[
            Literal["bd", "tv", "dvd"] | None,
            Field(description="Optional release source filter (`bd`, `tv`, `dvd`)."),
        ] = None,
        author_pattern: Annotated[
            str | None,
            Field(
                description="Optional fuzzy studio/fansub filter (e.g. 'StudioBand', 'YakuSub')."
            ),
        ] = None,
        include_aniskip: Annotated[
            bool, Field(description="Fetch OP/ED/recap timestamps from AniSkip v2.")
        ] = True,
    ) -> dict[str, Any]:
        """List all translations (dubs, fansubs, subJa, BD/TV, resolutions) for one episode.

        Also returns public `.ass`/`.vtt` download links and AniSkip OP/ED timestamps.
        Use `get_episode_subtitles` to read dialogue text, or `resolve_stream_or_play` to play.
        """
        try:
            await app.ensure_ready()
            resolved = await app.resolver.resolve(
                anilist_id=anilist_id, series_id=series_id, mal_id=mal_id, query=query
            )
            if not resolved.series_id:
                raise ValueError("Could not map anime to an Anime365 series_id.")
            eff_ep = episode_number + resolved.episode_offset
            return await app.watchability.get_episode_releases(
                series_id=resolved.series_id,
                mal_id=resolved.mal_id,
                episode_number=eff_ep,
                translation_type=translation_type,
                quality_type=quality_type,
                author_pattern=author_pattern,
                include_aniskip=include_aniskip,
            )
        except Exception as exc:
            raise _wrap_error(exc) from exc

    # =========================================================================
    # 3. PERSONAL LISTS, ATOMIC UPDATES, STUDIO PREFS & 2-WAY SYNC
    # =========================================================================

    @mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
    async def get_my_lists(
        source: Annotated[
            Literal["merged", "anilist", "anime365", "watch_next"],
            Field(
                description=(
                    "`merged`: side-by-side diff of AniList & Anime365; "
                    "`anilist`: AniList lists; `anime365`: Anime365 /api/me/anime-list; "
                    "`watch_next`: Anime365 /api/me/watch-next queue."
                )
            ),
        ] = "merged",
        status_filter: Annotated[
            Literal["CURRENT", "PLANNING", "COMPLETED", "PAUSED", "DROPPED", "REPEATING"] | None,
            Field(description="Optional status filter (AniList naming; mapped for Anime365)."),
        ] = None,
        custom_list: Annotated[
            str | None, Field(description="Optional AniList custom list name filter.")
        ] = None,
        query: Annotated[
            str | None, Field(description="Optional case-insensitive title substring filter.")
        ] = None,
        anilist_username: Annotated[
            str | None,
            Field(description="Optional public AniList username (overrides configured user)."),
        ] = None,
        offset: Annotated[int, Field(ge=0, description="Pagination offset.")] = 0,
        limit: Annotated[int, Field(ge=1, le=200, description="Max items returned (1-200).")] = 50,
    ) -> dict[str, Any]:
        """Read your AniList watchlists, Anime365 My List, Watch Next queue, or merged diff.

        To filter your lists by actual dub/fansub/BD availability on Anime365, use `find_watchable`.
        To reconcile differences between AniList and Anime365, use `sync_lists`.
        """
        try:
            await app.ensure_ready()
            q = query.lower().strip() if query else None

            if source == "watch_next":
                items = await app.a365.get_watch_next(limit=min(limit, 100), offset=offset)
                out = [
                    {
                        "series_id": it.series.id,
                        "title": it.series.title,
                        "list_status": it.status,
                        "episode_id": int(it.episode.id),
                        "episode_int": it.episode.episode_int,
                        "episode_title": it.episode.episode_title,
                        "display_date": it.display_date.text,
                    }
                    for it in items
                    if not q or q in it.series.title.lower()
                ]
                return {"source": "watch_next", "count": len(out), "items": out}

            a365_status_map = {
                "CURRENT": "watching",
                "PLANNING": "planned",
                "COMPLETED": "completed",
                "PAUSED": "on_hold",
                "DROPPED": "dropped",
                "REPEATING": "rewatching",
            }

            if source == "anime365":
                a365_entries = await app.a365.get_all_my_anime_list(
                    status=a365_status_map[status_filter] if status_filter else None  # type: ignore[arg-type]
                )
                rows = [
                    {
                        "series_id": e.series_id,
                        "title": e.series.title,
                        "status": e.status,
                        "episodes": e.episodes,
                        "score": e.score,
                        "rewatches": e.rewatches,
                        "comment": e.comment,
                        "updated_at": e.updated_date_time,
                    }
                    for e in a365_entries
                    if not q or q in e.series.title.lower()
                ]
                total = len(rows)
                page_rows = rows[offset : offset + limit]
                return {
                    "source": "anime365",
                    "total": total,
                    "offset": offset,
                    "has_more": offset + len(page_rows) < total,
                    "items": page_rows,
                }

            # Fetch AniList entries.
            al_entries = await app.anilist.get_user_lists(
                user_name=anilist_username,
                status=status_filter,
            )
            al_rows: list[dict[str, Any]] = []
            for e in al_entries:
                media = e.get("media") or {}
                title_r = (media.get("title") or {}).get("romaji") or ""
                title_e = (media.get("title") or {}).get("english") or ""
                if q and q not in title_r.lower() and q not in title_e.lower():
                    continue
                if custom_list:
                    cl = e.get("customLists") or {}
                    if isinstance(cl, dict) and not cl.get(custom_list):
                        continue
                al_rows.append(
                    {
                        "anilist_id": int(e["mediaId"]),
                        "mal_id": media.get("idMal"),
                        "title": title_r,
                        "title_en": title_e or None,
                        "status": e.get("status"),
                        "progress": e.get("progress"),
                        "episodes_total": media.get("episodes"),
                        "score_raw": e.get("score"),
                        "repeat": e.get("repeat"),
                        "priority": e.get("priority"),
                        "notes": e.get("notes"),
                        "media_status": media.get("status"),
                        "average_score": media.get("averageScore"),
                        "updated_at": e.get("updatedAt"),
                    }
                )

            if source == "anilist" or not app.a365.has_token:
                total = len(al_rows)
                page_rows = al_rows[offset : offset + limit]
                return {
                    "source": "anilist",
                    "note": (
                        "Anime365 token not configured; showing AniList only."
                        if source == "merged" and not app.a365.has_token
                        else None
                    ),
                    "total": total,
                    "offset": offset,
                    "has_more": offset + len(page_rows) < total,
                    "items": page_rows,
                }

            # Merged side-by-side diff.
            a365_all = await app.a365.get_all_my_anime_list()
            a365_by_series = {e.series_id: e for e in a365_all}
            res_map = await app.resolver.resolve_many_anilist(
                [(r["anilist_id"], r["mal_id"]) for r in al_rows]
            )
            seen_series: set[int] = set()
            merged: list[dict[str, Any]] = []
            for r in al_rows:
                res = res_map.get(r["anilist_id"])
                sid = res.series_id if res else None
                a365_e = a365_by_series.get(sid) if sid else None
                if sid:
                    seen_series.add(sid)
                in_sync = bool(
                    a365_e
                    and int(r["progress"] or 0) == int(a365_e.episodes)
                    and _status_equivalent(str(r["status"]), a365_e.status)
                    and al_score_to_a365(r["score_raw"]) == int(a365_e.score)
                )
                merged.append(
                    {
                        "anilist_id": r["anilist_id"],
                        "series_id": sid,
                        "title": r["title"],
                        "anilist": {
                            "status": r["status"],
                            "progress": r["progress"],
                            "score_raw": r["score_raw"],
                        },
                        "anime365": (
                            {
                                "status": a365_e.status,
                                "episodes": a365_e.episodes,
                                "score": a365_e.score,
                            }
                            if a365_e
                            else None
                        ),
                        "in_sync": in_sync,
                    }
                )

            # Include Anime365-only entries not present on AniList.
            if not custom_list:
                unseen_sids = [sid for sid in a365_by_series if sid not in seen_series]
                idx_by_sid = await app.store.lookup_series_bulk_by_id(unseen_sids)
                for sid in unseen_sids:
                    a365_e = a365_by_series[sid]
                    if status_filter and a365_e.status != a365_status_map.get(status_filter):
                        continue
                    if q and q not in a365_e.series.title.lower():
                        continue
                    idx_row = idx_by_sid.get(sid)
                    merged.append(
                        {
                            "anilist_id": idx_row.get("anilist_id") if idx_row else None,
                            "series_id": sid,
                            "title": a365_e.series.title,
                            "anilist": None,
                            "anime365": {
                                "status": a365_e.status,
                                "episodes": a365_e.episodes,
                                "score": a365_e.score,
                            },
                            "in_sync": False,
                        }
                    )

            total = len(merged)
            page_rows = merged[offset : offset + limit]
            return {
                "source": "merged",
                "total": total,
                "offset": offset,
                "has_more": offset + len(page_rows) < total,
                "out_of_sync_count": sum(1 for m in merged if not m["in_sync"]),
                "items": page_rows,
            }
        except Exception as exc:
            raise _wrap_error(exc) from exc

    @mcp.tool(
        annotations={
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        }
    )
    async def update_watch_progress(
        anilist_id: Annotated[int | None, Field(description="AniList media ID.")] = None,
        series_id: Annotated[int | None, Field(description="Anime365 series ID.")] = None,
        mal_id: Annotated[int | None, Field(description="MyAnimeList ID.")] = None,
        query: Annotated[str | None, Field(description="Title query if IDs are unknown.")] = None,
        status: Annotated[
            str | None,
            Field(
                description=(
                    "Status in AniList (`CURRENT`, `PLANNING`, `COMPLETED`, `PAUSED`, "
                    "`DROPPED`, `REPEATING`) or Anime365 (`watching`, `planned`, `completed`, "
                    "`on_hold`, `dropped`) vocabulary."
                )
            ),
        ] = None,
        progress: Annotated[
            int | None, Field(ge=0, description="Watched episode count (integer >= 0).")
        ] = None,
        score_raw: Annotated[
            int | None,
            Field(
                ge=0,
                le=100,
                description=(
                    "Score on AniList 0-100 scale (mapped to 0-10 on Anime365, e.g. 85 -> 8)."
                ),
            ),
        ] = None,
        notes: Annotated[
            str | None, Field(description="Personal note / comment synced to both lists.")
        ] = None,
        repeat: Annotated[int | None, Field(ge=0, description="AniList rewatch count.")] = None,
        priority: Annotated[
            int | None, Field(ge=0, le=5, description="AniList planning priority (0-5).")
        ] = None,
        custom_lists: Annotated[
            list[str] | None, Field(description="AniList custom list names to assign.")
        ] = None,
        delete: Annotated[
            bool, Field(description="Set True to delete the title from the target list(s).")
        ] = False,
        target: Annotated[
            Literal["both", "anilist", "anime365"],
            Field(description="Platforms to update (default: both)."),
        ] = "both",
    ) -> dict[str, Any]:
        """Atomically update or remove an anime across BOTH AniList and Anime365.

        Resolves IDs automatically, applies split-entry episode offsets, writes AniList
        `scoreRaw` (0-100) cleanly without format drift, and updates the 3-way sync baseline.
        For bulk reconciliation across your entire library, use `sync_lists`.
        """
        try:
            await app.ensure_ready()
            return await app.sync_engine.atomic_update(
                anilist_id=anilist_id,
                series_id=series_id,
                mal_id=mal_id,
                query=query,
                status=status,
                progress=progress,
                score_raw=score_raw,
                notes=notes,
                repeat=repeat,
                priority=priority,
                custom_lists=custom_lists,
                delete=delete,
                target=target,
            )
        except Exception as exc:
            raise _wrap_error(exc) from exc

    @mcp.tool(
        annotations={
            "readOnlyHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        }
    )
    async def manage_studio_preferences(
        action: Annotated[
            Literal["list", "get", "set", "delete"],
            Field(description="Operation to perform on studio/quality preferences."),
        ] = "list",
        scope: Annotated[
            str,
            Field(
                description=(
                    "'global' for default preference, or 'al:<anilist_id>' / 'a365:<series_id>' "
                    "for per-series override (e.g. 'al:154587')."
                )
            ),
        ] = "global",
        translation_type: Annotated[
            Literal["voiceRu", "subRu", "subEn", "subJa", "voiceEn", "voiceUk", "subUk", "raw"]
            | None,
            Field(description="Preferred translation type when action='set'."),
        ] = None,
        author_pattern: Annotated[
            str | None,
            Field(
                description="Preferred studio/fansub name substring (e.g. 'StudioBand', 'YakuSub')."
            ),
        ] = None,
        quality_type: Annotated[
            Literal["bd", "tv", "dvd"] | None,
            Field(description="Preferred source quality (`bd`, `tv`, `dvd`)."),
        ] = None,
        min_height: Annotated[
            int | None,
            Field(ge=360, le=2160, description="Minimum vertical resolution (e.g. 1080)."),
        ] = None,
    ) -> dict[str, Any]:
        """Manage global and per-series dub/fansub/BD preferences in local SQLite.

        Preferences stored here automatically guide `find_watchable`, `release_radar`, and
        `resolve_stream_or_play`.
        """
        try:
            await app.ensure_ready()
            if action == "list":
                return {"preferences": await app.store.list_studio_prefs()}
            if not _STUDIO_SCOPE_RE.match(scope):
                raise ValueError(
                    f"Invalid scope '{scope}'. Expected 'global', 'al:<anilist_id>', "
                    "or 'a365:<series_id>'."
                )
            if action == "get":
                return {"scope": scope, "preference": await app.store.get_studio_pref(scope)}
            if action == "delete":
                deleted = await app.store.delete_studio_pref(scope)
                return {"scope": scope, "deleted": deleted}
            saved = await app.store.set_studio_pref(
                scope,
                translation_type=translation_type,
                author_pattern=author_pattern,
                quality_type=quality_type,
                min_height=min_height,
            )
            return {"saved": saved}
        except Exception as exc:
            raise _wrap_error(exc) from exc

    @mcp.tool(
        annotations={
            "readOnlyHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        }
    )
    async def sync_lists(
        dry_run: Annotated[
            bool,
            Field(description=("Preview planned sync operations & conflicts without writing.")),
        ] = True,
        conflict_policy: Annotated[
            ConflictPolicy,
            Field(
                description=(
                    "How to resolve entries modified on both sides: "
                    "`higher_progress` (default), `anilist_wins`, `anime365_wins`, or `manual`."
                )
            ),
        ] = "higher_progress",
        direction: Annotated[
            Literal["both", "anilist_to_a365", "a365_to_anilist"],
            Field(description="Sync direction (default: both)."),
        ] = "both",
    ) -> dict[str, Any]:
        """Run 3-way merge bidirectional sync between Anime365 My List and AniList.

        Requires both AniList OAuth and Anime365 free access_token (no Anime365 premium
        subscription needed). Preserves AniList `REPEATING` status and sub-10 scores,
        never auto-deletes entries missing on one side, and skips ambiguous split entries safely.
        """
        try:
            await app.ensure_ready()
            return await app.sync_engine.sync(
                dry_run=dry_run,
                conflict_policy=conflict_policy,
                direction=direction,
            )
        except Exception as exc:
            raise _wrap_error(exc) from exc

    # =========================================================================
    # 4. WATCHABILITY, RELEASE RADAR, FRANCHISE AUDIT & STATS
    # =========================================================================

    @mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
    async def find_watchable(
        list_status: Annotated[
            Literal["PLANNING", "CURRENT", "PAUSED", "ALL"],
            Field(description="Which AniList list to filter (default: PLANNING)."),
        ] = "PLANNING",
        translation_type: Annotated[
            Literal["voiceRu", "subRu", "subEn", "subJa", "voiceEn", "voiceUk", "subUk", "raw"]
            | None,
            Field(description="Required translation type (falls back to saved studio preference)."),
        ] = None,
        author_pattern: Annotated[
            str | None,
            Field(description="Required studio/fansub name (fuzzy match, e.g. 'StudioBand')."),
        ] = None,
        quality_type: Annotated[
            Literal["bd", "tv", "dvd"] | None,
            Field(description="Required source quality (e.g. 'bd' for Blu-ray only)."),
        ] = None,
        min_height: Annotated[
            int | None, Field(ge=360, le=2160, description="Minimum resolution height (e.g. 1080).")
        ] = None,
        binge_ready: Annotated[
            bool,
            Field(
                description=("If True, only return FINISHED shows where 100% of episodes match.")
            ),
        ] = False,
        genres: Annotated[
            list[str] | None, Field(description="Required AniList genres (all must match).")
        ] = None,
        tags: Annotated[
            list[str] | None,
            Field(description="Required non-spoiler AniList tags with rank >= 50%."),
        ] = None,
        media_format: Annotated[
            Literal["TV", "TV_SHORT", "MOVIE", "SPECIAL", "OVA", "ONA"] | None,
            Field(description="Optional format filter."),
        ] = None,
        max_episodes: Annotated[
            int | None, Field(ge=1, description="Maximum episode count (e.g. 13 for 1-cour shows).")
        ] = None,
        min_score: Annotated[
            int | None, Field(ge=0, le=100, description="Minimum AniList averageScore (0-100).")
        ] = None,
        anilist_username: Annotated[
            str | None, Field(description="Optional public AniList username.")
        ] = None,
        max_candidates: Annotated[
            int,
            Field(ge=1, le=80, description="Max filtered AniList entries to probe on Anime365."),
        ] = 35,
        limit: Annotated[int, Field(ge=1, le=50, description="Max matching shows returned.")] = 20,
    ) -> dict[str, Any]:
        """Answer 'what from my AniList backlog is actually watchable right now on Anime365?'.

        Cross-joins your AniList list/tags/scores against real Anime365 episode translation
        coverage (dub/fansub studio, Blu-ray quality, resolution, and full-cour binge readiness).
        Zero Anime365 subscription required.
        """
        try:
            await app.ensure_ready()
            return await app.watchability.find_watchable(
                list_status=list_status,
                anilist_username=anilist_username,
                translation_type=translation_type,
                author_pattern=author_pattern,
                quality_type=quality_type,
                min_height=min_height,
                binge_ready=binge_ready,
                genres=genres,
                tags=tags,
                media_format=media_format,
                max_episodes=max_episodes,
                min_score=min_score,
                max_candidates=max_candidates,
                limit=limit,
            )
        except Exception as exc:
            raise _wrap_error(exc) from exc

    @mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
    async def release_radar(
        anilist_username: Annotated[
            str | None, Field(description="Optional public AniList username.")
        ] = None,
        check_bd_upgrades: Annotated[
            bool, Field(description="Also check finished PLANNING/PAUSED shows for Blu-ray drops.")
        ] = True,
        recent_feed_limit: Annotated[
            int, Field(ge=20, le=200, description="Number of recent Anime365 feed items to scan.")
        ] = 120,
    ) -> dict[str, Any]:
        """3-stage ongoing tracker, studio release delay ETAs, recent drops, and BD radar.

        Tracks every AniList `CURRENT` show across: JP broadcast (`AiringSchedule`) ->
        RAW/subEn live on Anime365 -> your preferred studio/dub live on Anime365, with
        empirical median studio lag hours. Zero Anime365 subscription required.
        """
        try:
            await app.ensure_ready()
            return await app.watchability.release_radar(
                anilist_username=anilist_username,
                check_bd_upgrades=check_bd_upgrades,
                recent_feed_limit=recent_feed_limit,
            )
        except Exception as exc:
            raise _wrap_error(exc) from exc

    @mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
    async def audit_franchise(
        min_score: Annotated[
            int,
            Field(
                ge=0,
                le=100,
                description=(
                    "Only audit franchises of watched shows rated >= min_score (0 = all)."
                ),
            ),
        ] = 70,
        relation_types: Annotated[
            list[Literal["SEQUEL", "PREQUEL", "SIDE_STORY", "SPIN_OFF", "PARENT", "ALTERNATIVE"]]
            | None,
            Field(
                description=(
                    "AniList relation types (default: SEQUEL, SIDE_STORY, PREQUEL, SPIN_OFF)."
                )
            ),
        ] = None,
        check_availability: Annotated[
            bool, Field(description="Check whether missing installments are already on Anime365.")
        ] = True,
        anilist_username: Annotated[
            str | None, Field(description="Optional public AniList username.")
        ] = None,
        limit: Annotated[int, Field(ge=1, le=60, description="Max missing titles returned.")] = 30,
    ) -> dict[str, Any]:
        """Find released sequels, movies, OVAs, and side stories missing from your AniList.

        Walks AniList `Media.relations` from your COMPLETED/CURRENT anime and checks Anime365
        for availability/Blu-ray coverage. Zero Anime365 subscription required.
        """
        try:
            await app.ensure_ready()
            return await app.watchability.audit_franchise(
                anilist_username=anilist_username,
                min_score=min_score,
                relation_types=list(relation_types) if relation_types else None,
                check_availability=check_availability,
                limit=limit,
            )
        except Exception as exc:
            raise _wrap_error(exc) from exc

    @mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
    async def get_watch_stats(
        anilist_username: Annotated[
            str | None, Field(description="Optional public AniList username.")
        ] = None,
    ) -> dict[str, Any]:
        """Get AniList watch statistics (genres, tags, studios, score curve, hours)."""
        try:
            await app.ensure_ready()
            user = await app.anilist.get_user_statistics(user_name=anilist_username)
            stats = ((user.get("statistics") or {}).get("anime")) or {}
            prefs = await app.store.list_studio_prefs()
            cache = await app.store.get_stats()
            return {
                "user": {
                    "id": user.get("id"),
                    "name": user.get("name"),
                    "site_url": user.get("siteUrl"),
                },
                "anime_statistics": {
                    "count": stats.get("count"),
                    "episodes_watched": stats.get("episodesWatched"),
                    "hours_watched": round(float(stats.get("minutesWatched") or 0) / 60.0, 1),
                    "mean_score": stats.get("meanScore"),
                    "std_dev": stats.get("standardDeviation"),
                    "statuses": stats.get("statuses"),
                    "formats": stats.get("formats"),
                    "top_genres": stats.get("genres"),
                    "top_tags": [
                        {
                            "tag": (t.get("tag") or {}).get("name"),
                            "count": t.get("count"),
                            "mean_score": t.get("meanScore"),
                        }
                        for t in (stats.get("tags") or [])
                    ],
                    "top_studios": [
                        {
                            "studio": (s.get("studio") or {}).get("name"),
                            "count": s.get("count"),
                            "mean_score": s.get("meanScore"),
                        }
                        for s in (stats.get("studios") or [])
                    ],
                    "score_distribution": stats.get("scores"),
                },
                "studio_preferences": prefs,
                "local_index_counts": cache["counts"],
            }
        except Exception as exc:
            raise _wrap_error(exc) from exc

    # =========================================================================
    # 5. SUBTITLES, DUAL-SUB IMMERSION, FTS5 QUOTE SEARCH & ANKI MINING
    # =========================================================================

    @mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
    async def get_episode_subtitles(
        episode_number: Annotated[int, Field(ge=1, description="Main episode number (1-based).")],
        anilist_id: Annotated[int | None, Field(description="AniList media ID.")] = None,
        series_id: Annotated[int | None, Field(description="Anime365 series ID.")] = None,
        mal_id: Annotated[int | None, Field(description="MyAnimeList ID.")] = None,
        query: Annotated[str | None, Field(description="Title query if IDs are unknown.")] = None,
        primary_lang: Annotated[
            Literal["subJa", "subEn", "subRu", "subUk"],
            Field(description="Primary subtitle track (default: subJa)."),
        ] = "subJa",
        secondary_lang: Annotated[
            Literal["subRu", "subEn", "subJa", "subUk"] | None,
            Field(
                description="Optional paired second language aligned by timestamp & BD/TV quality."
            ),
        ] = None,
        translation_id: Annotated[
            int | None,
            Field(description="Explicit translation_id to fetch instead of auto-picking."),
        ] = None,
        at_time: Annotated[
            str | None,
            Field(description="Center window around timestamp (e.g. '14:22' or '01:02:15')."),
        ] = None,
        around_line: Annotated[
            int | None, Field(ge=0, description="Center window around a 0-based line_index.")
        ] = None,
        context_lines: Annotated[
            int,
            Field(ge=1, le=60, description="Lines before/after when using at_time/around_line."),
        ] = 12,
        offset: Annotated[int, Field(ge=0, description="Start line offset when paging.")] = 0,
        limit: Annotated[int, Field(ge=1, le=250, description="Max lines returned per call.")] = 60,
        include_signs: Annotated[
            bool, Field(description="Keep ASS sign/OP/ED styles (default: False, dialogue only).")
        ] = False,
    ) -> dict[str, Any]:
        """Download & clean public Anime365 .ass/.vtt dialogue (with optional dual-sub pairing).

        Works with ZERO Anime365 auth or subscription. Automatically caches cleaned lines into
        local SQLite FTS5 for `search_quotes` and `mine_anki_card`.
        """
        try:
            await app.ensure_ready()
            resolved = await app.resolver.resolve(
                anilist_id=anilist_id, series_id=series_id, mal_id=mal_id, query=query
            )
            if not resolved.series_id:
                raise ValueError("Could not map anime to an Anime365 series_id.")
            return await app.subtitles.get_episode_dialogue(
                series_id=resolved.series_id,
                anilist_id=resolved.anilist_id,
                episode_number=episode_number + resolved.episode_offset,
                primary_lang=primary_lang,
                secondary_lang=secondary_lang,
                translation_id=translation_id,
                at_time=at_time,
                around_line=around_line,
                context_lines=context_lines,
                offset=offset,
                limit=limit,
                include_signs=include_signs,
            )
        except Exception as exc:
            raise _wrap_error(exc) from exc

    @mcp.tool(
        annotations={
            "readOnlyHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        }
    )
    async def index_subtitles(
        lang: Annotated[
            Literal["subRu", "subEn", "subJa", "subUk"],
            Field(description="Subtitle language track to index (default: subRu)."),
        ] = "subRu",
        anilist_id: Annotated[
            int | None, Field(description="Index one specific anime by AniList ID.")
        ] = None,
        series_id: Annotated[
            int | None, Field(description="Index one specific anime by Anime365 series ID.")
        ] = None,
        from_list_status: Annotated[
            Literal["COMPLETED", "CURRENT", "PLANNING"] | None,
            Field(
                description="Or batch-index episodes from your AniList list (politely throttled)."
            ),
        ] = None,
        anilist_username: Annotated[
            str | None, Field(description="Optional public AniList username.")
        ] = None,
        episodes_per_series: Annotated[
            int,
            Field(
                ge=1,
                le=50,
                description=("Max episodes per series (use 1 for fast Planning difficulty scan)."),
            ),
        ] = 3,
        max_series: Annotated[
            int, Field(ge=1, le=40, description="Max series per call when batch-indexing a list.")
        ] = 15,
    ) -> dict[str, Any]:
        """Download and index public Anime365 softsubs into local SQLite FTS5 for offline search.

        Zero Anime365 auth/subscription needed. Politely throttled (~2 req/s) and skips
        already-indexed translations. Use `search_quotes` or `analyze_immersion_difficulty` next.
        """
        try:
            await app.ensure_ready()
            targets: list[tuple[int, int | None]] = []

            if anilist_id is not None or series_id is not None:
                res = await app.resolver.resolve(anilist_id=anilist_id, series_id=series_id)
                if not res.series_id:
                    raise ValueError("Could not map anime to an Anime365 series_id.")
                targets.append((res.series_id, res.anilist_id))
            elif from_list_status is not None:
                entries = await app.anilist.get_user_lists(
                    user_name=anilist_username, status=from_list_status
                )
                sample = entries[:max_series]
                res_map = await app.resolver.resolve_many_anilist(
                    [(int(e["mediaId"]), (e.get("media") or {}).get("idMal")) for e in sample]
                )
                for e in sample:
                    aid = int(e["mediaId"])
                    res = res_map.get(aid)
                    if res and res.series_id:
                        targets.append((res.series_id, aid))
            else:
                raise ValueError("Specify `anilist_id`, `series_id`, or `from_list_status`.")

            indexed_count = 0
            skipped_no_sub = 0
            errors: list[str] = []

            for sid, aid in targets:
                try:
                    series = await app.a365.get_series_by_id(sid)
                    main_eps = [
                        (ep_num, int(e.id))
                        for e in (series.episodes or [])
                        if (ep_num := parse_main_episode_int(e)) is not None
                    ]
                    main_eps.sort(key=lambda x: x[0])
                    chosen_eps = main_eps[:episodes_per_series]
                    if not chosen_eps:
                        continue
                    trs = await app.a365.get_translations_for_episodes(
                        [eid for _, eid in chosen_eps]
                    )
                    by_ep: dict[int, list[Any]] = {}
                    for tr in trs:
                        if tr.episode_id:
                            by_ep.setdefault(int(tr.episode_id), []).append(tr)
                    for ep_num, eid in chosen_eps:
                        candidates = app.subtitles.rank_subtitle_translations(
                            by_ep.get(eid) or [], lang_type=lang
                        )
                        hit = await app.subtitles.ensure_first_available(
                            candidates, anilist_id=aid, episode_int=ep_num
                        )
                        if hit is None:
                            skipped_no_sub += 1
                            continue
                        indexed_count += 1
                        await asyncio.sleep(0.35)
                except Exception as exc:
                    errors.append(f"series {sid}: {exc}")

            stats = await app.store.get_stats()
            return {
                "lang": lang,
                "series_targeted": len(targets),
                "episodes_indexed": indexed_count,
                "episodes_without_lang": skipped_no_sub,
                "errors": errors[:10],
                "total_fts_docs": stats["counts"]["subtitle_docs"],
                "total_fts_lines": stats["counts"]["subtitle_lines"],
            }
        except Exception as exc:
            raise _wrap_error(exc) from exc

    @mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": False})
    async def search_quotes(
        query: Annotated[
            str,
            Field(
                description=("FTS5 query (word, quoted phrase '\"my phrase\"', or prefix 'term*').")
            ),
        ],
        lang: Annotated[
            Literal["subJa", "subEn", "subRu", "subUk"] | None,
            Field(description="Optional subtitle language filter."),
        ] = None,
        anilist_id: Annotated[
            int | None, Field(description="Restrict search to one AniList ID.")
        ] = None,
        series_id: Annotated[
            int | None, Field(description="Restrict search to one Anime365 series ID.")
        ] = None,
        only_completed: Annotated[
            bool,
            Field(description="Restrict search strictly to anime in your AniList COMPLETED list."),
        ] = False,
        anilist_username: Annotated[
            str | None, Field(description="Optional public AniList username for `only_completed`.")
        ] = None,
        offset: Annotated[int, Field(ge=0, description="Pagination offset.")] = 0,
        limit: Annotated[int, Field(ge=1, le=100, description="Max matches returned.")] = 25,
    ) -> dict[str, Any]:
        """Instant offline SQLite FTS5 full-text search across indexed anime subtitles.

        Run `index_subtitles` or `get_episode_subtitles` first to populate the local corpus.
        Returns matching lines with exact timestamps, show/episode info, and line_index for
        `get_episode_subtitles(around_line=...)` or `mine_anki_card`.
        """
        try:
            await app.ensure_ready()
            al_ids: list[int] | None = [anilist_id] if anilist_id is not None else None
            s_ids: list[int] | None = [series_id] if series_id is not None else None

            if only_completed:
                completed = await app.anilist.get_user_lists(
                    user_name=anilist_username, status="COMPLETED"
                )
                completed_ids = [int(e["mediaId"]) for e in completed]
                al_ids = (
                    [i for i in al_ids if i in set(completed_ids)]
                    if al_ids is not None
                    else completed_ids
                )
                if not al_ids:
                    return {
                        "total": 0,
                        "offset": offset,
                        "limit": limit,
                        "has_more": False,
                        "matches": [],
                    }

            res = await app.store.search_subtitle_fts(
                query,
                lang=lang,
                series_ids=s_ids,
                anilist_ids=al_ids,
                limit=limit,
                offset=offset,
            )
            for m in res["matches"]:
                m["timestamp"] = format_ms(int(m["start_ms"]))
            return res
        except Exception as exc:
            raise _wrap_error(exc) from exc

    @mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
    async def analyze_immersion_difficulty(
        lang: Annotated[
            Literal["subJa", "subEn"],
            Field(description="Target immersion language (`subJa` or `subEn`)."),
        ] = "subJa",
        anilist_id: Annotated[
            int | None, Field(description="Analyze one specific anime by AniList ID.")
        ] = None,
        series_id: Annotated[
            int | None, Field(description="Analyze one specific anime by Anime365 series ID.")
        ] = None,
        episode_number: Annotated[
            int, Field(ge=1, description="Episode number to sample (default: 1).")
        ] = 1,
        rank_list_status: Annotated[
            Literal["PLANNING", "CURRENT", "PAUSED"] | None,
            Field(
                description="Or rank up to `max_series` titles from your AniList list by i+1 ease."
            ),
        ] = None,
        anilist_username: Annotated[
            str | None, Field(description="Optional public AniList username.")
        ] = None,
        use_anki: Annotated[
            bool,
            Field(
                description=(
                    "Pull known words from local AnkiConnect (http://127.0.0.1:8765) "
                    "for % known coverage."
                )
            ),
        ] = True,
        anki_deck: Annotated[
            str | None, Field(description="Optional Anki deck name to read known cards from.")
        ] = None,
        anki_fields: Annotated[
            list[str] | None,
            Field(description="Optional Anki field names containing target vocab words."),
        ] = None,
        max_series: Annotated[
            int, Field(ge=1, le=25, description="Max backlog titles to evaluate when ranking.")
        ] = 12,
    ) -> dict[str, Any]:
        """Measure Japanese/English subtitle difficulty or rank your AniList backlog for Anki i+1.

        Downloads public `.ass`/`.vtt` for Episode 1 (zero subscription needed), computes speech
        rate (chars/min), unique vocabulary density, and—when local AnkiConnect is open—actual
        `% known words` and distance from the 92% i+1 comprehension sweet spot.
        """
        try:
            await app.ensure_ready()
            anki_connected = False
            known_words: set[str] | None = None
            anki_note: str | None = None
            if use_anki:
                anki_connected, words, err = await app.subtitles.fetch_anki_known_words(
                    deck_name=anki_deck, field_names=anki_fields, lang=lang
                )
                if anki_connected:
                    known_words = words
                else:
                    anki_note = (
                        f"AnkiConnect unavailable ({err}); returning standalone difficulty metrics."
                    )

            targets: list[tuple[int, int | None, str | None]] = []
            if anilist_id is not None or series_id is not None:
                res = await app.resolver.resolve(anilist_id=anilist_id, series_id=series_id)
                if not res.series_id:
                    raise ValueError("Could not map anime to an Anime365 series_id.")
                targets.append((res.series_id, res.anilist_id, res.title))
            elif rank_list_status is not None:
                entries = await app.anilist.get_user_lists(
                    user_name=anilist_username, status=rank_list_status
                )
                sample = entries[:max_series]
                res_map = await app.resolver.resolve_many_anilist(
                    [(int(e["mediaId"]), (e.get("media") or {}).get("idMal")) for e in sample]
                )
                for e in sample:
                    aid = int(e["mediaId"])
                    res = res_map.get(aid)
                    title = ((e.get("media") or {}).get("title") or {}).get("romaji")
                    if res and res.series_id:
                        targets.append((res.series_id, aid, title))
            else:
                raise ValueError("Specify `anilist_id`, `series_id`, or `rank_list_status`.")

            ranked: list[dict[str, Any]] = []
            missing_sub: list[dict[str, Any]] = []

            for sid, aid, title in targets:
                try:
                    series = await app.a365.get_series_by_id(sid)
                    ep = next(
                        (
                            e
                            for e in (series.episodes or [])
                            if parse_main_episode_int(e) == episode_number
                        ),
                        None,
                    )
                    if not ep:
                        missing_sub.append(
                            {
                                "anilist_id": aid,
                                "series_id": sid,
                                "title": title,
                                "error": f"Episode {episode_number} not found",
                            }
                        )
                        continue
                    trs = await app.a365.get_translations_for_episodes([int(ep.id)])
                    candidates = app.subtitles.rank_subtitle_translations(trs, lang_type=lang)
                    hit = await app.subtitles.ensure_first_available(
                        candidates, anilist_id=aid, episode_int=episode_number
                    )
                    if hit is None:
                        missing_sub.append({"anilist_id": aid, "series_id": sid, "title": title})
                        continue
                    picked, doc, lines = hit
                    metrics = app.subtitles.score_lines_difficulty(
                        lines,
                        lang=lang,
                        duration_ms=int(doc.get("duration_ms") or 0),
                        known_words=known_words,
                    )
                    ranked.append(
                        {
                            "anilist_id": aid,
                            "series_id": sid,
                            "title": title or (series.titles.romaji if series.titles else str(sid)),
                            "episode_number": episode_number,
                            "translation_id": int(picked.id),
                            "quality_type": picked.quality_type,
                            **metrics,
                        }
                    )
                except Exception as exc:
                    missing_sub.append(
                        {"anilist_id": aid, "series_id": sid, "title": title, "error": str(exc)}
                    )

            if known_words is not None:
                ranked.sort(
                    key=lambda x: (
                        x["i_plus_1_distance"] if x["i_plus_1_distance"] is not None else 999.0,
                        x["chars_per_min"],
                    )
                )
            else:
                ranked.sort(key=lambda x: (x["unique_tokens"], x["chars_per_min"]))

            return {
                "lang": lang,
                "anki_connected": anki_connected,
                "anki_known_words_count": len(known_words) if known_words is not None else 0,
                "anki_note": anki_note,
                "ranked_count": len(ranked),
                "ranked": ranked,
                "without_target_subs": missing_sub,
            }
        except Exception as exc:
            raise _wrap_error(exc) from exc

    @mcp.tool(
        annotations={
            "readOnlyHint": False,
            "destructiveHint": False,
            "openWorldHint": True,
        }
    )
    async def mine_anki_card(
        translation_id: Annotated[
            int, Field(description="Primary subtitle translation_id (from get_episode_subtitles).")
        ],
        line_index: Annotated[
            int | None,
            Field(
                ge=0, description="0-based line_index from get_episode_subtitles / search_quotes."
            ),
        ] = None,
        at_time: Annotated[
            str | None, Field(description="Alternative to line_index: timestamp like '14:22'.")
        ] = None,
        secondary_translation_id: Annotated[
            int | None, Field(description="Optional native-language translation_id for card back.")
        ] = None,
        deck_name: Annotated[str, Field(description="Target Anki deck name.")] = "Anime Mining",
        model_name: Annotated[str, Field(description="Target Anki note type/model.")] = "Basic",
        front_field: Annotated[
            str, Field(description="Note field name for sentence front.")
        ] = "Front",
        back_field: Annotated[
            str, Field(description="Note field name for translation/context back.")
        ] = "Back",
        tags: Annotated[list[str] | None, Field(description="Extra Anki tags.")] = None,
        include_media: Annotated[
            bool,
            Field(
                description=(
                    "Extract MP3 audio + frame via ffmpeg (needs ffmpeg + Anime365 premium)."
                )
            ),
        ] = False,
    ) -> dict[str, Any]:
        """Create an Anki sentence-mining card via local AnkiConnect from an anime subtitle line."""
        try:
            await app.ensure_ready()
            return await app.subtitles.mine_anki_card(
                translation_id=translation_id,
                line_index=line_index,
                at_time=at_time,
                secondary_translation_id=secondary_translation_id,
                deck_name=deck_name,
                model_name=model_name,
                front_field=front_field,
                back_field=back_field,
                tags=tags,
                include_media=include_media,
            )
        except Exception as exc:
            raise _wrap_error(exc) from exc

    # =========================================================================
    # 6. STREAM RESOLUTION & SAFE LOCAL PLAYBACK
    # =========================================================================

    @mcp.tool(
        annotations={
            "readOnlyHint": False,
            "openWorldHint": True,
        }
    )
    async def resolve_stream_or_play(
        episode_number: Annotated[int, Field(ge=1, description="Main episode number (1-based).")],
        anilist_id: Annotated[int | None, Field(description="AniList media ID.")] = None,
        series_id: Annotated[int | None, Field(description="Anime365 series ID.")] = None,
        mal_id: Annotated[int | None, Field(description="MyAnimeList ID.")] = None,
        query: Annotated[str | None, Field(description="Title query if IDs are unknown.")] = None,
        translation_id: Annotated[
            int | None, Field(description="Explicit translation_id (overrides auto-selection).")
        ] = None,
        translation_type: Annotated[
            Literal["voiceRu", "subRu", "subEn", "subJa", "voiceEn", "voiceUk", "subUk", "raw"]
            | None,
            Field(description="Optional preferred translation type."),
        ] = None,
        author_pattern: Annotated[
            str | None, Field(description="Optional studio/fansub filter.")
        ] = None,
        quality_type: Annotated[
            Literal["bd", "tv", "dvd"] | None,
            Field(description="Optional source quality (`bd`/`tv`)."),
        ] = None,
        secondary_sub_lang: Annotated[
            Literal["subRu", "subEn", "subJa", "subUk"] | None,
            Field(
                description=("Attach a second local .ass track for dual-sub playback in IINA/mpv.")
            ),
        ] = None,
        launch_player: Annotated[
            Literal["none", "iina", "mpv", "browser"],
            Field(
                description=(
                    "`none`: return watch URL, subtitles, AniSkip & stream info; "
                    "`browser`: open Anime365 page; `iina`/`mpv`: launch local player with subs."
                )
            ),
        ] = "none",
    ) -> dict[str, Any]:
        """Resolve watch URL, public subs, AniSkip, stream URLs, or launch IINA/mpv/browser.

        Automatically applies saved per-series/global studio preferences, preserves multipart
        `stream[].urls` segment order, and never passes `access_token` to external players.
        """
        try:
            await app.ensure_ready()
            resolved = await app.resolver.resolve(
                anilist_id=anilist_id, series_id=series_id, mal_id=mal_id, query=query
            )
            if not resolved.series_id:
                raise ValueError("Could not map anime to an Anime365 series_id.")
            return await app.watchability.resolve_stream_or_play(
                series_id=resolved.series_id,
                mal_id=resolved.mal_id,
                anilist_id=resolved.anilist_id,
                episode_number=episode_number + resolved.episode_offset,
                translation_id=translation_id,
                translation_type=translation_type,
                author_pattern=author_pattern,
                quality_type=quality_type,
                secondary_sub_lang=secondary_sub_lang,
                launch_player=launch_player,
            )
        except Exception as exc:
            raise _wrap_error(exc) from exc

    return mcp
