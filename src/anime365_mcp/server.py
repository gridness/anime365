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
from collections import Counter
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
from anime365_mcp.sync_engine import (
    ConflictPolicy,
    _status_equivalent,
    al_score_to_a365,
    format_sync_result,
)
from anime365_mcp.watchability import _author_matches

_STUDIO_SCOPE_RE = re.compile(r"^(?:global|(?:al|a365):\d+)$")

INSTRUCTIONS = """\
Unified AniList + Anime365 (Smotret-Anime) MCP server: catalog search, watchlists, 2-way sync,
dub/fansub/BD availability, public .ass/.vtt subtitles, FTS5 quote search, Anki mining, playback.

Routing & efficiency rules:
- Do NOT call `status` preemptively; call only on auth errors or if `catalog_index.indexed == 0`.
- Watch links: use `watch_url` from `get_anime` or `get_episode_releases`; do NOT call
  `resolve_stream_or_play` unless launching IINA/mpv/browser or explicitly needing direct streams.
- List diffs: use `get_my_lists(source="merged", summary_by_category=True)` or
  `only_out_of_sync=True` instead of paging all entries.
- Sync: preview with `sync_lists(dry_run=True)` (compact by default); use `update_watch_progress`
  for single titles or split entries.
- Subtitles & quotes (100% public, zero sub needed): `get_episode_subtitles` (compact by default),
  `index_subtitles` (supports `author_pattern`, `all_translations=True`, `episode_start`),
  `search_quotes` (offline FTS5). For spoken JP/EN verification use `extract_audio_clip`.
- Triage & immersion: `find_watchable`, `release_radar`, `audit_franchise`,
  `analyze_immersion_difficulty`, `mine_anki_card`, `manage_studio_preferences`.
"""


def _wrap_error(exc: Exception) -> ToolError:
    if isinstance(
        exc, (Anime365Error, Anime365NetworkError, AniListError, ValueError, RuntimeError)
    ):
        return ToolError(str(exc))
    return ToolError(f"{type(exc).__name__}: {exc}")


def _fmt_al_brief(al: dict[str, Any]) -> str:
    return f"{al.get('status')} {al.get('progress') or 0}ep ★{al.get('score_raw') or 0}"


def _fmt_a365_brief(a3: dict[str, Any]) -> str:
    return f"{a3.get('status')} {a3.get('episodes') or 0}ep ★{a3.get('score') or 0}"


def _compact_merged_line(item: dict[str, Any]) -> str:
    aid = item.get("anilist_id")
    sid = item.get("series_id")
    title = item.get("title") or str(aid or sid)
    al = item.get("anilist")
    a3 = item.get("anime365")
    if al and a3:
        return (
            f"[al:{aid}/s:{sid}] {title} | AL: {_fmt_al_brief(al)} vs A365: {_fmt_a365_brief(a3)}"
        )
    if al:
        return f"[al:{aid}/s:{sid}] {title} | {_fmt_al_brief(al)}"
    return f"[s:{sid}] {title} | {_fmt_a365_brief(a3 or {})}"


def _best_watch_urls_by_type(per_ep_trs: list[dict[str, Any]]) -> dict[str, str]:
    best: dict[str, tuple[tuple[int, int], str]] = {}
    for tr in per_ep_trs:
        url = tr.get("url")
        t_type = tr.get("type")
        if not url or not t_type:
            continue
        rank = (1 if tr.get("quality_type") == "bd" else 0, int(tr.get("height") or 0))
        prev = best.get(t_type)
        if prev is None or rank > prev[0]:
            best[t_type] = (rank, str(url))
    return {k: v[1] for k, v in sorted(best.items())}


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
    async def status(
        include_audit: Annotated[
            bool, Field(description="Include recent sync_audit rows (default: False).")
        ] = False,
    ) -> dict[str, Any]:
        """Inspect AniList & Anime365 auth, token expiry, rate limits, and SQLite cache.

        Call only when troubleshooting auth/sync failures or checking empty cache state.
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
            result: dict[str, Any] = {
                "version": __version__,
                "anilist": al_info,
                "anime365": a365_info,
                "cache": cache_stats,
            }
            if include_audit:
                result["recent_sync_events"] = await app.store.get_recent_sync_audit(limit=5)
            return result
        except Exception as exc:
            raise _wrap_error(exc) from exc

    @mcp.tool(annotations={"readOnlyHint": False, "idempotentHint": True, "openWorldHint": True})
    async def refresh_catalog_index(
        force_full: Annotated[
            bool, Field(description="Re-scan from ID 0 instead of incremental afterId.")
        ] = False,
        include_fribb: Annotated[
            bool, Field(description="Also refresh Fribb cross-DB ID map (weekly TTL).")
        ] = True,
    ) -> dict[str, Any]:
        """Incrementally mirror Anime365 series IDs into local SQLite for O(1) AniList joins."""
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
        query: Annotated[str | None, Field(description="Title (EN/Romaji/RU/JP).")] = None,
        source: Annotated[
            Literal["both", "anilist", "anime365"],
            Field(description="Search source (default: both)."),
        ] = "both",
        season: Annotated[
            Literal["WINTER", "SPRING", "SUMMER", "FALL", "AUTUMN"] | None,
            Field(description="Season filter."),
        ] = None,
        year: Annotated[int | None, Field(description="Release year.")] = None,
        media_status: Annotated[
            Literal["RELEASING", "FINISHED", "NOT_YET_RELEASED", "CANCELLED", "HIATUS"] | None,
            Field(description="Airing status filter."),
        ] = None,
        media_format: Annotated[
            Literal["TV", "TV_SHORT", "MOVIE", "SPECIAL", "OVA", "ONA", "MUSIC"] | None,
            Field(description="Format filter."),
        ] = None,
        genres: Annotated[list[str] | None, Field(description="AniList genres.")] = None,
        tags: Annotated[list[str] | None, Field(description="AniList tags.")] = None,
        min_score: Annotated[
            int | None, Field(ge=0, le=100, description="Min AniList score (0-100).")
        ] = None,
        page: Annotated[int, Field(ge=1, description="Page (1-based).")] = 1,
        limit: Annotated[int, Field(ge=1, le=50, description="Max results per source.")] = 15,
    ) -> dict[str, Any]:
        """Search AniList and/or Anime365 with unified IDs, your AniList status, and catalog stats.

        Use `get_anime` next for full metadata & episode links; `find_watchable` for backlog triage.
        """
        try:
            await app.ensure_ready()
            stats = await app.store.get_stats()
            out: dict[str, Any] = {
                "source": source,
                "page": page,
                "catalog_index": {
                    "indexed": stats["counts"]["series_index"],
                    "max_series_id": int(stats["meta"].get("catalog_last_after_id") or 0),
                },
            }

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
                    item: dict[str, Any] = {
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
                    mle = m.get("mediaListEntry")
                    if mle:
                        item["my_list"] = {
                            "status": mle.get("status"),
                            "progress": mle.get("progress"),
                            "score_raw": mle.get("score"),
                        }
                    al_items.append(item)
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
                        "Anime365 requires `year` alongside `season`; season filter skipped."
                    )
                out["anime365"] = a365_block

            return out
        except Exception as exc:
            raise _wrap_error(exc) from exc

    @mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
    async def get_anime(
        anilist_id: Annotated[int | None, Field(description="AniList ID.")] = None,
        series_id: Annotated[int | None, Field(description="Anime365 series ID.")] = None,
        mal_id: Annotated[int | None, Field(description="MAL ID.")] = None,
        query: Annotated[str | None, Field(description="Title query.")] = None,
        include_spoilers: Annotated[
            bool, Field(description="Include spoiler tags (default: False).")
        ] = False,
        include_release_matrix: Annotated[
            bool, Field(description="Include Anime365 release coverage & direct watch URLs.")
        ] = True,
    ) -> dict[str, Any]:
        """Unified AniList + Anime365 profile: metadata, list state, release matrix, watch URLs.

        Includes direct per-type `watch_urls` on short OVAs/movies (<=4 eps) and ep 1 / next ep.
        For all studios & AniSkip chapters of one episode, call `get_episode_releases`.
        """
        try:
            await app.ensure_ready()
            resolved = await app.resolver.resolve(
                anilist_id=anilist_id, series_id=series_id, mal_id=mal_id, query=query
            )
            if not resolved.anilist_id and not resolved.series_id:
                raise ValueError("Could not resolve anime from the provided identifier or query.")

            result: dict[str, Any] = {"ids": resolved.to_dict()}
            my_progress = 0

            if resolved.anilist_id:
                media = await app.anilist.get_media_details(media_id=resolved.anilist_id)
                if media:
                    mle = media.get("mediaListEntry")
                    if mle and mle.get("progress"):
                        my_progress = int(mle["progress"])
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
                        "my_list_entry": mle,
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
                if app.a365.has_token:
                    try:
                        entry = await app.a365.get_my_anime_list_entry(resolved.series_id)
                        if entry:
                            a365_block["my_list_entry"] = entry.model_dump(mode="json")
                            if my_progress == 0 and entry.episodes:
                                my_progress = int(entry.episodes)
                        else:
                            a365_block["my_list_entry"] = None
                    except Exception:
                        pass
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
                    per_ep = matrix.get("per_episode") or {}
                    attach_all = len(main_eps) <= 4
                    highlight_eps = {1, my_progress + 1}
                    for ep_row in a365_block["episodes"]:
                        ep_n = ep_row["episode_number"]
                        if attach_all or ep_n in highlight_eps:
                            urls = _best_watch_urls_by_type(per_ep.get(str(ep_n)) or [])
                            if urls:
                                ep_row["watch_urls"] = urls
                result["anime365"] = a365_block

            result["studio_preference"] = await app.store.resolve_studio_pref(
                anilist_id=resolved.anilist_id, series_id=resolved.series_id
            )
            return result
        except Exception as exc:
            raise _wrap_error(exc) from exc

    @mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
    async def get_episode_releases(
        episode_number: Annotated[int, Field(ge=1, description="1-based episode number.")],
        anilist_id: Annotated[int | None, Field(description="AniList ID.")] = None,
        series_id: Annotated[int | None, Field(description="Anime365 series ID.")] = None,
        mal_id: Annotated[int | None, Field(description="MAL ID.")] = None,
        query: Annotated[str | None, Field(description="Title query.")] = None,
        translation_type: Annotated[
            Literal["voiceRu", "subRu", "subEn", "subJa", "voiceEn", "voiceUk", "subUk", "raw"]
            | None,
            Field(description="Type filter."),
        ] = None,
        quality_type: Annotated[
            Literal["bd", "tv", "dvd"] | None,
            Field(description="Quality filter."),
        ] = None,
        author_pattern: Annotated[
            str | None, Field(description="Fuzzy studio/fansub filter.")
        ] = None,
        include_aniskip: Annotated[
            bool, Field(description="Include AniSkip OP/ED timestamps.")
        ] = True,
        compact: Annotated[
            bool,
            Field(description="Slim output capped per group (default: True); False for full JSON."),
        ] = True,
        max_per_type: Annotated[
            int | None, Field(ge=1, le=100, description="Optional max releases per type group.")
        ] = None,
    ) -> dict[str, Any]:
        """List translations (dubs/subs/raw, BD/TV, studios, watch_url) & AniSkip for one episode.

        Already returns `watch_url`; do not call `resolve_stream_or_play` just to get links.
        Use `get_episode_subtitles` for dialogue text or `resolve_stream_or_play` to launch player.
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
                compact=compact,
                max_per_type=max_per_type,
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
            Field(description="`merged` diff, `anilist`, `anime365`, or `watch_next` queue."),
        ] = "merged",
        status_filter: Annotated[
            Literal["CURRENT", "PLANNING", "COMPLETED", "PAUSED", "DROPPED", "REPEATING"] | None,
            Field(description="AniList-style status filter."),
        ] = None,
        custom_list: Annotated[str | None, Field(description="AniList custom list filter.")] = None,
        query: Annotated[str | None, Field(description="Title substring filter.")] = None,
        only_out_of_sync: Annotated[
            bool, Field(description="For `merged`: return only mismatched entries.")
        ] = False,
        diff_kind: Annotated[
            Literal["both_diff", "only_anilist", "only_anime365", "split"] | None,
            Field(description="For `merged`: filter by diff category."),
        ] = None,
        summary_by_category: Annotated[
            bool,
            Field(description="For `merged`: return compact categorized diff summary in one call."),
        ] = False,
        anilist_username: Annotated[
            str | None, Field(description="Public AniList username override.")
        ] = None,
        offset: Annotated[int, Field(ge=0, description="Pagination offset.")] = 0,
        limit: Annotated[int, Field(ge=1, le=200, description="Max items (1-200).")] = 50,
    ) -> dict[str, Any]:
        """Read AniList, Anime365 My List, Watch Next, or a merged diff.

        For library diff questions, set `source="merged", summary_by_category=True` (or
        `only_out_of_sync=True`) to avoid paging in-sync items. Use `sync_lists` to reconcile.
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
            sid_counts = Counter(
                res.series_id
                for r in al_rows
                if (res := res_map.get(r["anilist_id"])) and res.series_id
            )
            seen_series: set[int] = set()
            merged: list[dict[str, Any]] = []
            for r in al_rows:
                res = res_map.get(r["anilist_id"])
                sid = res.series_id if res else None
                a365_e = a365_by_series.get(sid) if sid else None
                if sid:
                    seen_series.add(sid)
                is_split = bool(sid and sid_counts[sid] > 1)
                if is_split:
                    in_sync = False
                    kind = "split"
                elif a365_e is None:
                    in_sync = False
                    kind = "only_anilist"
                else:
                    in_sync = bool(
                        int(r["progress"] or 0) == int(a365_e.episodes)
                        and _status_equivalent(str(r["status"]), a365_e.status)
                        and al_score_to_a365(r["score_raw"]) == int(a365_e.score)
                    )
                    kind = "in_sync" if in_sync else "both_diff"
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
                        "diff_kind": kind,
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
                            "diff_kind": "only_anime365",
                        }
                    )

            kind_counts = Counter(m["diff_kind"] for m in merged)
            out_of_sync_total = len(merged) - kind_counts["in_sync"]
            summary = {
                "anilist_total": len(al_rows),
                "anime365_total": len(a365_all),
                "merged_total": len(merged),
                "in_sync": kind_counts["in_sync"],
                "out_of_sync": out_of_sync_total,
                "both_diff": kind_counts["both_diff"],
                "only_anilist": kind_counts["only_anilist"],
                "only_anime365": kind_counts["only_anime365"],
                "split": kind_counts["split"],
            }

            if summary_by_category:
                cats = (
                    [diff_kind]
                    if diff_kind
                    else ["split", "both_diff", "only_anilist", "only_anime365"]
                )
                per_cat_cap = limit if diff_kind else min(limit, 30)
                categories: dict[str, Any] = {}
                for cat in cats:
                    cat_rows = [m for m in merged if m["diff_kind"] == cat]
                    categories[cat] = {
                        "total": len(cat_rows),
                        "returned": min(len(cat_rows), per_cat_cap),
                        "truncated": max(0, len(cat_rows) - per_cat_cap),
                        "items": [_compact_merged_line(m) for m in cat_rows[:per_cat_cap]],
                    }
                return {
                    "source": "merged",
                    "summary": summary,
                    "categories": categories,
                }

            filtered = merged
            if diff_kind:
                filtered = [m for m in filtered if m["diff_kind"] == diff_kind]
            elif only_out_of_sync:
                filtered = [m for m in filtered if not m["in_sync"]]

            total = len(filtered)
            page_rows = filtered[offset : offset + limit]
            return {
                "source": "merged",
                "total": total,
                "offset": offset,
                "has_more": offset + len(page_rows) < total,
                "out_of_sync_count": out_of_sync_total,
                "summary": summary,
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
        anilist_id: Annotated[int | None, Field(description="AniList ID.")] = None,
        series_id: Annotated[int | None, Field(description="Anime365 series ID.")] = None,
        mal_id: Annotated[int | None, Field(description="MAL ID.")] = None,
        query: Annotated[str | None, Field(description="Title query.")] = None,
        status: Annotated[
            str | None,
            Field(
                description=(
                    "AniList (CURRENT/PLANNING/COMPLETED/PAUSED/DROPPED/REPEATING) or "
                    "Anime365 (watching/planned/completed/on_hold/dropped)."
                )
            ),
        ] = None,
        progress: Annotated[int | None, Field(ge=0, description="Watched episodes.")] = None,
        score_raw: Annotated[
            int | None, Field(ge=0, le=100, description="Score 0-100 (mapped 0-10 on A365).")
        ] = None,
        notes: Annotated[str | None, Field(description="Personal note/comment.")] = None,
        repeat: Annotated[int | None, Field(ge=0, description="AniList rewatch count.")] = None,
        priority: Annotated[
            int | None, Field(ge=0, le=5, description="AniList priority (0-5).")
        ] = None,
        custom_lists: Annotated[
            list[str] | None, Field(description="AniList custom lists.")
        ] = None,
        delete: Annotated[bool, Field(description="Delete from target list(s).")] = False,
        target: Annotated[
            Literal["both", "anilist", "anime365"],
            Field(description="Target platform(s)."),
        ] = "both",
    ) -> dict[str, Any]:
        """Atomically update or delete one anime on AniList and/or Anime365.

        Updates the 3-way sync baseline. For bulk library sync, use `sync_lists`.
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
            Literal["list", "get", "set", "delete"], Field(description="Operation.")
        ] = "list",
        scope: Annotated[
            str, Field(description="'global', 'al:<anilist_id>', or 'a365:<series_id>'.")
        ] = "global",
        translation_type: Annotated[
            Literal["voiceRu", "subRu", "subEn", "subJa", "voiceEn", "voiceUk", "subUk", "raw"]
            | None,
            Field(description="Preferred translation type."),
        ] = None,
        author_pattern: Annotated[
            str | None, Field(description="Preferred studio/fansub substring.")
        ] = None,
        quality_type: Annotated[
            Literal["bd", "tv", "dvd"] | None, Field(description="Preferred quality.")
        ] = None,
        min_height: Annotated[
            int | None, Field(ge=360, le=2160, description="Min height (e.g. 1080).")
        ] = None,
    ) -> dict[str, Any]:
        """Store global or per-series dub/fansub/BD preferences in SQLite."""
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
        dry_run: Annotated[bool, Field(description="Preview without writing.")] = True,
        conflict_policy: Annotated[
            ConflictPolicy,
            Field(description="`higher_progress`, `anilist_wins`, `anime365_wins`, or `manual`."),
        ] = "higher_progress",
        direction: Annotated[
            Literal["both", "anilist_to_a365", "a365_to_anilist"],
            Field(description="Sync direction."),
        ] = "both",
        include_actions: Annotated[
            Literal["none", "compact", "full"],
            Field(
                description="`compact` (default, <6KB), `none` (summary only), or `full` raw JSON."
            ),
        ] = "compact",
    ) -> dict[str, Any]:
        """3-way merge bidirectional sync between Anime365 My List and AniList.

        Preserves REPEATING and sub-10 scores, never auto-deletes, skips split entries.
        """
        try:
            await app.ensure_ready()
            res = await app.sync_engine.sync(
                dry_run=dry_run,
                conflict_policy=conflict_policy,
                direction=direction,
            )
            return format_sync_result(res, include_actions=include_actions)
        except Exception as exc:
            raise _wrap_error(exc) from exc

    # =========================================================================
    # 4. WATCHABILITY, RELEASE RADAR, FRANCHISE AUDIT & STATS
    # =========================================================================

    @mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
    async def find_watchable(
        list_status: Annotated[
            Literal["PLANNING", "CURRENT", "PAUSED", "ALL"],
            Field(description="AniList list to scan."),
        ] = "PLANNING",
        translation_type: Annotated[
            Literal["voiceRu", "subRu", "subEn", "subJa", "voiceEn", "voiceUk", "subUk", "raw"]
            | None,
            Field(description="Required type (else saved studio pref)."),
        ] = None,
        author_pattern: Annotated[
            str | None, Field(description="Required studio/fansub (fuzzy).")
        ] = None,
        quality_type: Annotated[
            Literal["bd", "tv", "dvd"] | None, Field(description="Required quality.")
        ] = None,
        min_height: Annotated[
            int | None, Field(ge=360, le=2160, description="Min resolution height.")
        ] = None,
        binge_ready: Annotated[
            bool, Field(description="Only FINISHED shows with 100% matching episodes.")
        ] = False,
        genres: Annotated[list[str] | None, Field(description="Required AniList genres.")] = None,
        tags: Annotated[
            list[str] | None, Field(description="Required non-spoiler AniList tags (>=50%).")
        ] = None,
        media_format: Annotated[
            Literal["TV", "TV_SHORT", "MOVIE", "SPECIAL", "OVA", "ONA"] | None,
            Field(description="Format filter."),
        ] = None,
        max_episodes: Annotated[int | None, Field(ge=1, description="Max episodes.")] = None,
        min_score: Annotated[
            int | None, Field(ge=0, le=100, description="Min AniList score (0-100).")
        ] = None,
        anilist_username: Annotated[
            str | None, Field(description="Public AniList username override.")
        ] = None,
        max_candidates: Annotated[
            int, Field(ge=1, le=80, description="Max AniList titles to probe.")
        ] = 35,
        limit: Annotated[int, Field(ge=1, le=50, description="Max matches returned.")] = 20,
    ) -> dict[str, Any]:
        """Filter your AniList backlog by real Anime365 dub/sub/BD readiness (no sub needed)."""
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
            str | None, Field(description="Public AniList username override.")
        ] = None,
        check_bd_upgrades: Annotated[
            bool, Field(description="Check finished PLANNING/PAUSED shows for Blu-ray drops.")
        ] = True,
        recent_feed_limit: Annotated[
            int, Field(ge=20, le=200, description="Recent Anime365 feed items to scan.")
        ] = 120,
    ) -> dict[str, Any]:
        """3-stage ongoing tracker (JP aired -> RAW/EN -> preferred studio), ETAs, and BD radar."""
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
            int, Field(ge=0, le=100, description="Only audit watched shows rated >= min_score.")
        ] = 70,
        relation_types: Annotated[
            list[Literal["SEQUEL", "PREQUEL", "SIDE_STORY", "SPIN_OFF", "PARENT", "ALTERNATIVE"]]
            | None,
            Field(description="AniList relation types."),
        ] = None,
        check_availability: Annotated[
            bool, Field(description="Check Anime365 availability & BD coverage.")
        ] = True,
        anilist_username: Annotated[
            str | None, Field(description="Public AniList username override.")
        ] = None,
        limit: Annotated[int, Field(ge=1, le=60, description="Max missing titles returned.")] = 30,
    ) -> dict[str, Any]:
        """Find released sequels/movies/OVAs of shows you liked that are missing from AniList."""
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
            str | None, Field(description="Public AniList username override.")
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
        episode_number: Annotated[int, Field(ge=1, description="1-based episode number.")],
        anilist_id: Annotated[int | None, Field(description="AniList ID.")] = None,
        series_id: Annotated[int | None, Field(description="Anime365 series ID.")] = None,
        mal_id: Annotated[int | None, Field(description="MAL ID.")] = None,
        query: Annotated[str | None, Field(description="Title query.")] = None,
        primary_lang: Annotated[
            Literal["subJa", "subEn", "subRu", "subUk"],
            Field(description="Primary subtitle track."),
        ] = "subJa",
        secondary_lang: Annotated[
            Literal["subRu", "subEn", "subJa", "subUk"] | None,
            Field(description="Optional paired second language."),
        ] = None,
        translation_id: Annotated[int | None, Field(description="Explicit translation_id.")] = None,
        author_pattern: Annotated[
            str | None, Field(description="Studio/group filter (e.g. 'Crunchyroll').")
        ] = None,
        at_time: Annotated[
            str | None, Field(description="Center window at timestamp (e.g. '14:22').")
        ] = None,
        around_line: Annotated[
            int | None, Field(ge=0, description="Center window at 0-based line_index.")
        ] = None,
        context_lines: Annotated[
            int, Field(ge=1, le=60, description="Lines before/after anchor.")
        ] = 12,
        offset: Annotated[int, Field(ge=0, description="Paging start line.")] = 0,
        limit: Annotated[int, Field(ge=1, le=250, description="Max lines returned.")] = 80,
        include_signs: Annotated[bool, Field(description="Keep ASS sign/OP/ED styles.")] = False,
        format: Annotated[
            Literal["compact", "json"],
            Field(description="`compact` ('mm:ss [idx] text', default) or `json`."),
        ] = "compact",
    ) -> dict[str, Any]:
        """Download & clean public Anime365 .ass/.vtt dialogue (with optional dual-sub pairing).

        Zero auth needed; auto-caches into local SQLite FTS5 for `search_quotes`.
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
                author_pattern=author_pattern,
                at_time=at_time,
                around_line=around_line,
                context_lines=context_lines,
                offset=offset,
                limit=limit,
                include_signs=include_signs,
                output_format=format,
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
            Field(description="Subtitle language track."),
        ] = "subRu",
        anilist_id: Annotated[int | None, Field(description="Single anime AniList ID.")] = None,
        series_id: Annotated[int | None, Field(description="Single anime series ID.")] = None,
        from_list_status: Annotated[
            Literal["COMPLETED", "CURRENT", "PLANNING"] | None,
            Field(description="Batch-index shows from your AniList list."),
        ] = None,
        anilist_username: Annotated[
            str | None, Field(description="Public AniList username override.")
        ] = None,
        episode_start: Annotated[
            int, Field(ge=1, description="First episode number to index (1-based).")
        ] = 1,
        episodes_per_series: Annotated[
            int, Field(ge=1, le=50, description="Max episodes per series from episode_start.")
        ] = 3,
        author_pattern: Annotated[
            str | None, Field(description="Optional studio/group filter (e.g. 'Crunchyroll').")
        ] = None,
        all_translations: Annotated[
            bool,
            Field(description="Index all downloadable softsubs (up to 5/ep) for one anime."),
        ] = False,
        max_series: Annotated[
            int, Field(ge=1, le=40, description="Max series in batch mode.")
        ] = 15,
    ) -> dict[str, Any]:
        """Download and index public Anime365 softsubs into SQLite FTS5 for `search_quotes`."""
        try:
            await app.ensure_ready()
            targets: list[tuple[int, int | None]] = []

            if anilist_id is not None or series_id is not None:
                res = await app.resolver.resolve(anilist_id=anilist_id, series_id=series_id)
                if not res.series_id:
                    raise ValueError("Could not map anime to an Anime365 series_id.")
                targets.append((res.series_id, res.anilist_id))
            elif from_list_status is not None:
                if all_translations:
                    raise ValueError(
                        "`all_translations=True` is only supported for a single anime "
                        "(`anilist_id` or `series_id`)."
                    )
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

            indexed_episodes = 0
            translations_indexed = 0
            skipped_no_sub = 0
            errors: list[str] = []

            for sid, aid in targets:
                try:
                    series = await app.a365.get_series_by_id(sid)
                    main_eps = [
                        (ep_num, int(e.id))
                        for e in (series.episodes or [])
                        if (ep_num := parse_main_episode_int(e)) is not None
                        and ep_num >= episode_start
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
                            by_ep.get(eid) or [],
                            lang_type=lang,
                            author_pattern=author_pattern,
                        )
                        if author_pattern:
                            candidates = [
                                t for t in candidates if _author_matches(t, author_pattern)
                            ]
                        if not candidates:
                            skipped_no_sub += 1
                            continue

                        if all_translations:
                            ep_hits = 0
                            for tr in candidates[:5]:
                                was_cached = (
                                    await app.store.get_subtitle_doc(int(tr.id)) is not None
                                )
                                try:
                                    _, lines = await app.subtitles.ensure_indexed(
                                        tr, anilist_id=aid, episode_int=ep_num
                                    )
                                    if lines:
                                        ep_hits += 1
                                        translations_indexed += 1
                                        if not was_cached:
                                            await asyncio.sleep(0.25)
                                except Exception:
                                    continue
                            if ep_hits:
                                indexed_episodes += 1
                            else:
                                skipped_no_sub += 1
                        else:
                            first_cached = (
                                await app.store.get_subtitle_doc(int(candidates[0].id)) is not None
                            )
                            hit = await app.subtitles.ensure_first_available(
                                candidates, anilist_id=aid, episode_int=ep_num
                            )
                            if hit is None:
                                skipped_no_sub += 1
                                continue
                            indexed_episodes += 1
                            translations_indexed += 1
                            if not first_cached:
                                await asyncio.sleep(0.35)
                except Exception as exc:
                    errors.append(f"series {sid}: {exc}")

            stats = await app.store.get_stats()
            return {
                "lang": lang,
                "series_targeted": len(targets),
                "episodes_indexed": indexed_episodes,
                "translations_indexed": translations_indexed,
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
            str, Field(description="FTS5 query (word, '\"phrase\"', or prefix 'term*').")
        ],
        lang: Annotated[
            Literal["subJa", "subEn", "subRu", "subUk"] | None,
            Field(description="Language filter."),
        ] = None,
        anilist_id: Annotated[int | None, Field(description="Filter by AniList ID.")] = None,
        series_id: Annotated[int | None, Field(description="Filter by series ID.")] = None,
        only_completed: Annotated[
            bool, Field(description="Restrict to AniList COMPLETED list.")
        ] = False,
        anilist_username: Annotated[
            str | None, Field(description="Public AniList username override.")
        ] = None,
        offset: Annotated[int, Field(ge=0, description="Pagination offset.")] = 0,
        limit: Annotated[int, Field(ge=1, le=100, description="Max matches.")] = 25,
        format: Annotated[
            Literal["compact", "json"],
            Field(description="`compact` (deduped metadata, default) or `json`."),
        ] = "compact",
    ) -> dict[str, Any]:
        """Instant offline SQLite FTS5 search across indexed anime subtitles.

        Run `index_subtitles` or `get_episode_subtitles` first. Use `around_line` next for context.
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
            if format == "compact":
                series_map: dict[str, dict[str, Any]] = {}
                tr_map: dict[str, dict[str, Any]] = {}
                lines: list[str] = []
                for m in res["matches"]:
                    sid_s = str(m["series_id"])
                    if sid_s not in series_map:
                        series_map[sid_s] = {
                            "anilist_id": m.get("anilist_id"),
                            "title": (
                                m.get("title_romaji") or m.get("title_en") or m.get("title_ru")
                            ),
                        }
                    tid_s = str(m["translation_id"])
                    if tid_s not in tr_map:
                        tr_map[tid_s] = {
                            "series_id": m["series_id"],
                            "ep": m.get("episode_int"),
                            "lang": m.get("lang"),
                            "q": m.get("quality_type"),
                            "authors": m.get("authors"),
                        }
                    ts = format_ms(int(m["start_ms"]))
                    ep_lbl = (
                        f"ep{m['episode_int']}"
                        if m.get("episode_int") is not None
                        else f"eid{m['episode_id']}"
                    )
                    lines.append(f"tr:{tid_s} {ep_lbl} {ts} [{m['line_index']}] {m['text']}")
                return {
                    "total": res["total"],
                    "offset": res["offset"],
                    "limit": res["limit"],
                    "has_more": res["has_more"],
                    "series": series_map,
                    "translations": tr_map,
                    "matches": lines,
                }

            for m in res["matches"]:
                m["timestamp"] = format_ms(int(m["start_ms"]))
            return res
        except Exception as exc:
            raise _wrap_error(exc) from exc

    @mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
    async def analyze_immersion_difficulty(
        lang: Annotated[Literal["subJa", "subEn"], Field(description="Target language.")] = "subJa",
        anilist_id: Annotated[int | None, Field(description="Single anime AniList ID.")] = None,
        series_id: Annotated[int | None, Field(description="Single anime series ID.")] = None,
        episode_number: Annotated[int, Field(ge=1, description="Episode to sample.")] = 1,
        rank_list_status: Annotated[
            Literal["PLANNING", "CURRENT", "PAUSED"] | None,
            Field(description="Or rank titles from AniList list by i+1 ease."),
        ] = None,
        anilist_username: Annotated[
            str | None, Field(description="Public AniList username override.")
        ] = None,
        use_anki: Annotated[
            bool, Field(description="Compare against local AnkiConnect known words.")
        ] = True,
        anki_deck: Annotated[str | None, Field(description="Anki deck name.")] = None,
        anki_fields: Annotated[
            list[str] | None, Field(description="Anki vocab field names.")
        ] = None,
        max_series: Annotated[
            int, Field(ge=1, le=25, description="Max backlog titles to rank.")
        ] = 12,
    ) -> dict[str, Any]:
        """Score subtitle difficulty or rank AniList backlog for Anki i+1 (92% known sweet spot)."""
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
        translation_id: Annotated[int, Field(description="Primary subtitle translation_id.")],
        line_index: Annotated[int | None, Field(ge=0, description="0-based line_index.")] = None,
        at_time: Annotated[
            str | None, Field(description="Timestamp alternative (e.g. '14:22').")
        ] = None,
        secondary_translation_id: Annotated[
            int | None, Field(description="Secondary translation_id for card back.")
        ] = None,
        deck_name: Annotated[str, Field(description="Anki deck name.")] = "Anime Mining",
        model_name: Annotated[str, Field(description="Anki note type.")] = "Basic",
        front_field: Annotated[str, Field(description="Front field name.")] = "Front",
        back_field: Annotated[str, Field(description="Back field name.")] = "Back",
        tags: Annotated[list[str] | None, Field(description="Extra Anki tags.")] = None,
        include_media: Annotated[
            bool, Field(description="Attach MP3 audio + frame via ffmpeg (needs premium).")
        ] = False,
    ) -> dict[str, Any]:
        """Create an Anki sentence-mining card via local AnkiConnect from a subtitle line."""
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
    # 6. STREAM RESOLUTION, PLAYBACK & AUDIO CLIP EXTRACTION
    # =========================================================================

    @mcp.tool(
        annotations={
            "readOnlyHint": False,
            "openWorldHint": True,
        }
    )
    async def resolve_stream_or_play(
        episode_number: Annotated[int, Field(ge=1, description="1-based episode number.")],
        anilist_id: Annotated[int | None, Field(description="AniList ID.")] = None,
        series_id: Annotated[int | None, Field(description="Anime365 series ID.")] = None,
        mal_id: Annotated[int | None, Field(description="MAL ID.")] = None,
        query: Annotated[str | None, Field(description="Title query.")] = None,
        translation_id: Annotated[int | None, Field(description="Explicit translation_id.")] = None,
        translation_type: Annotated[
            Literal["voiceRu", "subRu", "subEn", "subJa", "voiceEn", "voiceUk", "subUk", "raw"]
            | None,
            Field(description="Preferred type."),
        ] = None,
        author_pattern: Annotated[str | None, Field(description="Studio/fansub filter.")] = None,
        quality_type: Annotated[
            Literal["bd", "tv", "dvd"] | None, Field(description="Source quality.")
        ] = None,
        secondary_sub_lang: Annotated[
            Literal["subRu", "subEn", "subJa", "subUk"] | None,
            Field(description="Second .ass track for dual-sub in IINA/mpv."),
        ] = None,
        launch_player: Annotated[
            Literal["none", "iina", "mpv", "browser"],
            Field(description="`none`, `browser`, `iina`, or `mpv`."),
        ] = "none",
        include_streams: Annotated[
            Literal["none", "best", "all"],
            Field(
                description=(
                    "`none` (default, omits huge CDN URLs), `best` (top height), or `all`."
                )
            ),
        ] = "none",
    ) -> dict[str, Any]:
        """Launch IINA/mpv/browser with auto-attached subs, or fetch direct stream URLs.

        Do NOT call this just for watch URLs (already in `get_anime` / `get_episode_releases`).
        For short spoken audio clips, use `extract_audio_clip`.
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
                include_streams=include_streams,
            )
        except Exception as exc:
            raise _wrap_error(exc) from exc

    @mcp.tool(
        annotations={
            "readOnlyHint": False,
            "openWorldHint": True,
        }
    )
    async def extract_audio_clip(
        episode_number: Annotated[int, Field(ge=1, description="1-based episode number.")],
        start_time: Annotated[
            str, Field(description="Start timestamp (e.g. '12:15', '01:02:10', or seconds).")
        ],
        duration_sec: Annotated[
            float, Field(ge=1.0, le=60.0, description="Clip duration in seconds (1-60).")
        ] = 12.0,
        anilist_id: Annotated[int | None, Field(description="AniList ID.")] = None,
        series_id: Annotated[int | None, Field(description="Anime365 series ID.")] = None,
        mal_id: Annotated[int | None, Field(description="MAL ID.")] = None,
        query: Annotated[str | None, Field(description="Title query.")] = None,
        translation_id: Annotated[int | None, Field(description="Explicit translation_id.")] = None,
        translation_type: Annotated[
            Literal["raw", "voiceEn", "voiceRu", "voiceUk", "subJa", "subEn", "subRu", "subUk"]
            | None,
            Field(description="Audio source type (default: `raw` Japanese)."),
        ] = "raw",
        author_pattern: Annotated[
            str | None, Field(description="Optional studio/release filter.")
        ] = None,
        quality_type: Annotated[
            Literal["bd", "tv", "dvd"] | None, Field(description="Optional `bd`/`tv` filter.")
        ] = None,
        output_path: Annotated[
            str | None, Field(description="Optional target .mp3 path (else cached clips dir).")
        ] = None,
    ) -> dict[str, Any]:
        """Extract a short local MP3 clip from an episode stream via ffmpeg (needs premium).

        Use to verify spoken Japanese or dubbed lines without dumping stream URLs into context.
        """
        try:
            await app.ensure_ready()
            resolved = await app.resolver.resolve(
                anilist_id=anilist_id, series_id=series_id, mal_id=mal_id, query=query
            )
            if not resolved.series_id:
                raise ValueError("Could not map anime to an Anime365 series_id.")
            return await app.watchability.extract_audio_clip(
                series_id=resolved.series_id,
                episode_number=episode_number + resolved.episode_offset,
                start_time=start_time,
                duration_sec=duration_sec,
                anilist_id=resolved.anilist_id,
                translation_id=translation_id,
                translation_type=translation_type,
                author_pattern=author_pattern,
                quality_type=quality_type,
                output_path=output_path,
            )
        except Exception as exc:
            raise _wrap_error(exc) from exc

    return mcp
