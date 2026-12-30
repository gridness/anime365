# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""Transport-agnostic application service layer for Anime365 + AniList operations."""

from __future__ import annotations

import asyncio
from collections import Counter
from typing import Any, Literal

from anime365.errors import Anime365Error, Anime365NetworkError
from pydantic import ValidationError as PydanticValidationError

from anime365_cli import __version__
from anime365_cli.anilist_client import AniListError
from anime365_cli.anime365_client import (
    PersonalListReadStatus,
    parse_main_episode_int,
    parse_moment_id,
)
from anime365_cli.cli_output import format_quotes_compact
from anime365_cli.config import inspect_jwt_expiry
from anime365_cli.db import SchemaVersionError, normalize_studio_scope, parse_studio_scope
from anime365_cli.runtime import AppContext
from anime365_cli.subtitles import format_ms, parse_timestamp_to_ms
from anime365_cli.sync_engine import (
    ConflictPolicy,
    _status_equivalent,
    al_score_to_a365,
    format_sync_result,
)
from anime365_cli.watchability import _author_matches

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_NOT_FOUND = 3
EXIT_AUTH = 4
EXIT_RATE_LIMIT = 5


class ServiceError(Exception):
    """Typed domain error carrying a stable machine code, exit code, and optional hint."""

    code: str = "error"
    exit_code: int = EXIT_ERROR

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        exit_code: int | None = None,
        hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if exit_code is not None:
            self.exit_code = exit_code
        self.hint = hint

    def to_dict(self) -> dict[str, Any]:
        err: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.hint:
            err["hint"] = self.hint
        return {"ok": False, "error": err}


class ValidationError(ServiceError):
    code = "validation_error"
    exit_code = EXIT_USAGE


class NotFoundError(ServiceError):
    code = "not_found"
    exit_code = EXIT_NOT_FOUND


class AuthRequiredError(ServiceError):
    code = "auth_required"
    exit_code = EXIT_AUTH


class RateLimitError(ServiceError):
    code = "rate_limit"
    exit_code = EXIT_RATE_LIMIT


def classify_error(exc: Exception) -> ServiceError:
    """Convert low-level client/validation exceptions into semantic ServiceError."""
    if isinstance(exc, ServiceError):
        return exc
    if isinstance(exc, AniListError):
        if exc.status_code in {401, 403}:
            return AuthRequiredError(str(exc), hint="Run: anime365 auth anilist")
        if exc.status_code == 429 or exc.transient:
            return RateLimitError(str(exc), hint="Retry after backoff.")
        if exc.status_code == 404:
            return NotFoundError(str(exc))
        return ServiceError(str(exc), code="anilist_error")
    if isinstance(exc, Anime365NetworkError):
        return RateLimitError(str(exc), code="network_error", hint="Transient network error.")
    if isinstance(exc, Anime365Error):
        status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
        msg = str(exc)
        if status == 401 or "access_token" in msg or "isLogined" in msg:
            return AuthRequiredError(msg, hint="Run: anime365 auth anime365")
        if status == 429:
            return RateLimitError(msg, hint="Retry after backoff.")
        if status == 404:
            return NotFoundError(msg)
        return ServiceError(msg, code="anime365_error")
    if isinstance(exc, PydanticValidationError):
        return ServiceError(
            str(exc),
            code="api_parse_error",
            exit_code=EXIT_ERROR,
            hint="Unexpected upstream API payload shape.",
        )
    if isinstance(exc, SchemaVersionError):
        return ServiceError(
            str(exc),
            code="schema_version_error",
            exit_code=EXIT_ERROR,
            hint="Upgrade anime365-cli to a version supporting this database schema.",
        )
    if isinstance(exc, ValueError):
        msg = str(exc)
        low = msg.lower()
        if any(
            tok in low
            for tok in ("not found", "could not resolve", "could not map", "no downloadable")
        ):
            return NotFoundError(msg)
        if "authenticated" in low or "token is missing" in low:
            return AuthRequiredError(msg, hint="Run: anime365 auth status")
        return ValidationError(msg)
    if isinstance(exc, RuntimeError):
        msg = str(exc)
        if "access_token" in msg or "token" in msg.lower():
            return AuthRequiredError(msg, hint="Run: anime365 auth anime365")
        return ServiceError(msg, code="runtime_error")
    return ServiceError(f"{type(exc).__name__}: {exc}")


def _validate_timestamp_arg(raw: str | None) -> None:
    if raw is None:
        return
    try:
        parse_timestamp_to_ms(raw)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc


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


class Anime365Service:
    """High-level application operations backed by AppContext."""

    def __init__(self, app: AppContext) -> None:
        self.app = app

    # ----- 1. Status & Index -----

    async def status(self, *, include_audit: bool = False) -> dict[str, Any]:
        await self.app.ensure_ready()
        al_token = self.app.settings.get_anilist_token()
        al_jwt = inspect_jwt_expiry(al_token)
        al_info: dict[str, Any] = {
            "authenticated": bool(al_token),
            "configured_username": self.app.settings.get_anilist_username(),
            "token": al_jwt,
            "rate_limit": self.app.anilist.rate_limit_status(),
        }
        if al_token:
            try:
                viewer = await self.app.anilist.get_viewer(force_refresh=True)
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
            "authenticated": self.app.a365.has_token,
            "active_mirror": self.app.a365.active_site_url,
            "app_id": self.app.settings.anime365_app_id,
        }
        if self.app.a365.has_token:
            try:
                me = await self.app.a365.get_me()
                a365_info["user"] = {
                    "id": me.id,
                    "name": me.name,
                    "is_premium": me.is_premium,
                    "premium_until": me.premium_until,
                }
            except Exception as exc:
                a365_info["user_error"] = str(exc)

        cache_stats = await self.app.store.get_stats()
        result: dict[str, Any] = {
            "version": __version__,
            "paths": {
                "data_dir": str(self.app.settings.data_dir),
                "cache_dir": str(self.app.settings.cache_dir),
                "log_dir": str(self.app.settings.log_dir),
                "db_path": str(self.app.settings.db_path),
            },
            "anilist": al_info,
            "anime365": a365_info,
            "cache": cache_stats,
        }
        if include_audit:
            result["recent_sync_events"] = await self.app.store.get_recent_sync_audit(limit=5)
        return result

    async def refresh_catalog_index(
        self, *, force_full: bool = False, include_fribb: bool = True
    ) -> dict[str, Any]:
        await self.app.ensure_ready()
        catalog = await self.app.resolver.sync_catalog_index(force_full=force_full)
        fribb = (
            await self.app.resolver.refresh_fribb_map(force=force_full)
            if include_fribb
            else {"skipped": True}
        )
        return {"catalog": catalog, "fribb": fribb}

    # ----- 2. Discovery, Profile & Episode Releases -----

    async def search_anime(
        self,
        *,
        query: str | None = None,
        source: Literal["both", "anilist", "anime365"] = "both",
        season: Literal["WINTER", "SPRING", "SUMMER", "FALL", "AUTUMN"] | None = None,
        year: int | None = None,
        media_status: Literal["RELEASING", "FINISHED", "NOT_YET_RELEASED", "CANCELLED", "HIATUS"]
        | None = None,
        media_format: Literal["TV", "TV_SHORT", "MOVIE", "SPECIAL", "OVA", "ONA", "MUSIC"]
        | None = None,
        genres: list[str] | None = None,
        tags: list[str] | None = None,
        min_score: int | None = None,
        page: int = 1,
        limit: int = 15,
    ) -> dict[str, Any]:
        await self.app.ensure_ready()
        stats = await self.app.store.get_stats()
        out: dict[str, Any] = {
            "source": source,
            "page": page,
            "catalog_index": {
                "indexed": stats["counts"]["series_index"],
                "max_series_id": int(stats["meta"].get("catalog_last_after_id") or 0),
            },
        }

        if source in {"both", "anilist"}:
            al_res = await self.app.anilist.search_media(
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
            resolved_map = await self.app.resolver.resolve_many_anilist(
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
                1 if media_status == "RELEASING" else (0 if media_status == "FINISHED" else None)
            )
            series_list = await self.app.a365.search_series(
                query=query,
                year=year,
                season=season.lower() if season else None,
                series_type=a365_type,
                is_airing=is_airing,
                limit=limit,
                offset=(page - 1) * limit,
            )
            a365_items = [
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
                for s in series_list
            ]
            a365_block: dict[str, Any] = {"count": len(a365_items), "items": a365_items}
            if season and year is None:
                a365_block["note"] = (
                    "Anime365 requires `year` alongside `season`; season filter skipped."
                )
            out["anime365"] = a365_block

        return out

    async def get_anime(
        self,
        *,
        anilist_id: int | None = None,
        series_id: int | None = None,
        mal_id: int | None = None,
        query: str | None = None,
        include_spoilers: bool = False,
        include_release_matrix: bool = True,
    ) -> dict[str, Any]:
        await self.app.ensure_ready()
        resolved = await self.app.resolver.resolve(
            anilist_id=anilist_id, series_id=series_id, mal_id=mal_id, query=query
        )
        if not resolved.anilist_id and not resolved.series_id:
            raise NotFoundError("Could not resolve anime from the provided identifier or query.")

        result: dict[str, Any] = {"ids": resolved.to_dict()}
        my_progress = 0

        if resolved.anilist_id:
            media = await self.app.anilist.get_media_details(media_id=resolved.anilist_id)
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
            series = await self.app.a365.get_series_by_id(resolved.series_id)
            main_eps: list[dict[str, Any]] = [
                {
                    "episode_id": int(e.id),
                    "episode_number": ep_num,
                    "title": e.episode_title,
                    "type": e.episode_type,
                }
                for e in (series.episodes or [])
                if (ep_num := parse_main_episode_int(e)) is not None
            ]
            main_eps.sort(key=lambda x: int(x["episode_number"]))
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
            if self.app.a365.has_token:
                try:
                    entry = await self.app.a365.get_my_anime_list_entry(resolved.series_id)
                    if entry:
                        a365_block["my_list_entry"] = entry.model_dump(mode="json")
                        if my_progress == 0 and entry.episodes:
                            my_progress = int(entry.episodes)
                    else:
                        a365_block["my_list_entry"] = None
                except Exception:
                    pass
            if include_release_matrix:
                matrix = await self.app.watchability.get_series_release_matrix(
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

        result["studio_preference"] = await self.app.store.resolve_studio_pref(
            anilist_id=resolved.anilist_id, series_id=resolved.series_id
        )
        ep_prefs = await self.app.store.list_episode_studio_prefs(
            anilist_id=resolved.anilist_id, series_id=resolved.series_id
        )
        if ep_prefs:
            result["episode_preferences"] = ep_prefs
        return result

    async def get_episode_releases(
        self,
        *,
        episode_number: int,
        anilist_id: int | None = None,
        series_id: int | None = None,
        mal_id: int | None = None,
        query: str | None = None,
        translation_type: str | None = None,
        quality_type: Literal["bd", "tv", "dvd"] | None = None,
        author_pattern: str | None = None,
        include_aniskip: bool = True,
        compact: bool = True,
        max_per_type: int | None = None,
    ) -> dict[str, Any]:
        await self.app.ensure_ready()
        resolved = await self.app.resolver.resolve(
            anilist_id=anilist_id, series_id=series_id, mal_id=mal_id, query=query
        )
        if not resolved.series_id:
            raise NotFoundError("Could not map anime to an Anime365 series_id.")
        return await self.app.watchability.get_episode_releases(
            series_id=resolved.series_id,
            mal_id=resolved.mal_id,
            episode_number=episode_number + resolved.episode_offset,
            translation_type=translation_type,
            quality_type=quality_type,
            author_pattern=author_pattern,
            include_aniskip=include_aniskip,
            compact=compact,
            max_per_type=max_per_type,
        )

    async def get_series_coverage(
        self,
        *,
        anilist_id: int | None = None,
        series_id: int | None = None,
        mal_id: int | None = None,
        query: str | None = None,
        translation_type: str | None = None,
        quality_type: Literal["bd", "tv", "dvd"] | None = None,
        author_pattern: str | None = None,
        full_scan: bool = False,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        await self.app.ensure_ready()
        resolved = await self.app.resolver.resolve(
            anilist_id=anilist_id, series_id=series_id, mal_id=mal_id, query=query
        )
        if not resolved.series_id:
            raise NotFoundError("Could not map anime to an Anime365 series_id.")
        return await self.app.watchability.get_series_coverage(
            series_id=resolved.series_id,
            anilist_id=resolved.anilist_id,
            title=resolved.title,
            translation_type=translation_type,
            quality_type=quality_type,
            author_pattern=author_pattern,
            full_scan=full_scan,
            force_refresh=force_refresh,
        )

    # ----- 3. Personal Lists, Updates, Studio Prefs & Sync -----

    async def get_my_lists(
        self,
        *,
        source: Literal["merged", "anilist", "anime365", "watch_next"] = "merged",
        status_filter: Literal["CURRENT", "PLANNING", "COMPLETED", "PAUSED", "DROPPED", "REPEATING"]
        | None = None,
        custom_list: str | None = None,
        query: str | None = None,
        only_out_of_sync: bool = False,
        diff_kind: Literal["both_diff", "only_anilist", "only_anime365", "split"] | None = None,
        summary_by_category: bool = False,
        compact: bool = True,
        anilist_username: str | None = None,
        offset: int = 0,
        limit: int = 50,
        fetch_all: bool = False,
    ) -> dict[str, Any]:
        await self.app.ensure_ready()
        q = query.lower().strip() if query else None

        if source == "watch_next":
            if fetch_all:
                items = []
                cur_off = offset
                for _ in range(5):
                    chunk = await self.app.a365.get_watch_next(limit=100, offset=cur_off)
                    items.extend(chunk)
                    if len(chunk) < 100:
                        break
                    cur_off += len(chunk)
            else:
                items = await self.app.a365.get_watch_next(limit=min(limit, 100), offset=offset)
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

        a365_status_map: dict[str, PersonalListReadStatus] = {
            "CURRENT": "watching",
            "PLANNING": "planned",
            "COMPLETED": "completed",
            "PAUSED": "on_hold",
            "DROPPED": "dropped",
            "REPEATING": "rewatching",
        }

        if source == "anime365":
            a365_entries = await self.app.a365.get_all_my_anime_list(
                status=a365_status_map[status_filter] if status_filter else None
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
            page_rows = rows[offset:] if fetch_all else rows[offset : offset + limit]
            return {
                "source": "anime365",
                "total": total,
                "offset": offset,
                "has_more": offset + len(page_rows) < total,
                "items": page_rows,
            }

        al_entries = await self.app.anilist.get_user_lists(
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

        if source == "anilist" or not self.app.a365.has_token:
            total = len(al_rows)
            page_rows = al_rows[offset:] if fetch_all else al_rows[offset : offset + limit]
            return {
                "source": "anilist",
                "note": (
                    "Anime365 token not configured; showing AniList only."
                    if source == "merged" and not self.app.a365.has_token
                    else None
                ),
                "total": total,
                "offset": offset,
                "has_more": offset + len(page_rows) < total,
                "items": page_rows,
            }

        a365_all = await self.app.a365.get_all_my_anime_list()
        a365_by_series = {e.series_id: e for e in a365_all}
        res_map = await self.app.resolver.resolve_many_anilist(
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

        if not custom_list:
            unseen_sids = [sid for sid in a365_by_series if sid not in seen_series]
            idx_by_sid = await self.app.store.lookup_series_bulk_by_id(unseen_sids)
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
            per_cat_cap = None if fetch_all else (limit if diff_kind else min(limit, 30))
            categories: dict[str, Any] = {}
            for cat in cats:
                cat_rows = [m for m in merged if m["diff_kind"] == cat]
                slice_rows = cat_rows if per_cat_cap is None else cat_rows[:per_cat_cap]
                categories[cat] = {
                    "total": len(cat_rows),
                    "returned": len(slice_rows),
                    "truncated": max(0, len(cat_rows) - len(slice_rows)),
                    "items": [_compact_merged_line(m) for m in slice_rows],
                }
            return {"source": "merged", "summary": summary, "categories": categories}

        filtered = merged
        if diff_kind:
            filtered = [m for m in filtered if m["diff_kind"] == diff_kind]
        elif only_out_of_sync:
            filtered = [m for m in filtered if not m["in_sync"]]

        total = len(filtered)
        page_rows = filtered[offset:] if fetch_all else filtered[offset : offset + limit]
        items_out: list[Any] = (
            [_compact_merged_line(m) for m in page_rows]
            if (compact and (diff_kind or only_out_of_sync))
            else page_rows
        )
        return {
            "source": "merged",
            "total": total,
            "offset": offset,
            "has_more": offset + len(page_rows) < total,
            "out_of_sync_count": out_of_sync_total,
            "summary": summary,
            "items": items_out,
        }

    async def update_watch_progress(
        self,
        *,
        anilist_id: int | None = None,
        series_id: int | None = None,
        mal_id: int | None = None,
        query: str | None = None,
        status: str | None = None,
        progress: int | None = None,
        score_raw: int | None = None,
        notes: str | None = None,
        repeat: int | None = None,
        priority: int | None = None,
        custom_lists: list[str] | None = None,
        delete: bool = False,
        target: Literal["both", "anilist", "anime365"] = "both",
        dry_run: bool = False,
        sequential_progress: bool = True,
    ) -> dict[str, Any]:
        await self.app.ensure_ready()
        return await self.app.sync_engine.atomic_update(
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
            dry_run=dry_run,
            sequential_progress=sequential_progress,
        )

    async def batch_update_watch_progress(
        self,
        *,
        targets: list[dict[str, int]],
        status: str | None = None,
        progress: int | None = None,
        score_raw: int | None = None,
        notes: str | None = None,
        repeat: int | None = None,
        priority: int | None = None,
        custom_lists: list[str] | None = None,
        delete: bool = False,
        target: Literal["both", "anilist", "anime365"] = "both",
        dry_run: bool = False,
        sequential_progress: bool = True,
        concurrency: int = 3,
    ) -> dict[str, Any]:
        await self.app.ensure_ready()
        return await self.app.sync_engine.batch_atomic_update(
            targets=targets,
            status=status,
            progress=progress,
            score_raw=score_raw,
            notes=notes,
            repeat=repeat,
            priority=priority,
            custom_lists=custom_lists,
            delete=delete,
            target=target,
            dry_run=dry_run,
            sequential_progress=sequential_progress,
            concurrency=concurrency,
        )

    async def manage_studio_preferences(
        self,
        *,
        action: Literal["list", "get", "set", "delete"] = "list",
        scope: str | None = None,
        series_id: int | None = None,
        anilist_id: int | None = None,
        episodes: str | None = None,
        translation_type: str | None = None,
        author_pattern: str | None = None,
        quality_type: Literal["bd", "tv", "dvd"] | None = None,
        min_height: int | None = None,
    ) -> dict[str, Any]:
        await self.app.ensure_ready()
        filters_set = sum(v is not None for v in (scope, series_id, anilist_id))
        if filters_set > 1:
            raise ValidationError("Specify at most one of --scope, --a365, or --al.")
        resolved_scope = scope
        if series_id is not None:
            if series_id < 1:
                raise ValidationError("--a365 must be a positive integer.")
            resolved_scope = f"a365:{series_id}"
        elif anilist_id is not None:
            if anilist_id < 1:
                raise ValidationError("--al must be a positive integer.")
            resolved_scope = f"al:{anilist_id}"

        if action == "list":
            if episodes is not None:
                raise ValidationError("Cannot pass --episodes with action='list'; use --scope.")
            try:
                prefs = await self.app.store.list_studio_prefs(scope=resolved_scope)
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc
            return {"preferences": prefs}
        target_scope = "global" if resolved_scope is None else resolved_scope
        try:
            canonical_scope = normalize_studio_scope(target_scope, episodes=episodes)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        if action == "get":
            pref = await self.app.store.get_studio_pref(canonical_scope)
            out: dict[str, Any] = {"scope": canonical_scope, "preference": pref}
            if pref is None:
                kind, target_id, intervals = parse_studio_scope(canonical_scope)
                if (
                    intervals is not None
                    and len(intervals) == 1
                    and intervals[0][0] == intervals[0][1]
                ):
                    resolved = await self.app.store.resolve_studio_pref(
                        anilist_id=target_id if kind == "al" else None,
                        series_id=target_id if kind == "a365" else None,
                        episode_number=intervals[0][0],
                    )
                    if resolved is not None:
                        out["resolved"] = resolved
            return out
        if action == "delete":
            deleted = await self.app.store.delete_studio_pref(canonical_scope)
            return {"scope": canonical_scope, "deleted": deleted}
        saved = await self.app.store.set_studio_pref(
            canonical_scope,
            translation_type=translation_type,
            author_pattern=author_pattern,
            quality_type=quality_type,
            min_height=min_height,
        )
        return {"saved": saved}

    async def sync_lists(
        self,
        *,
        dry_run: bool = True,
        conflict_policy: ConflictPolicy = "higher_progress",
        direction: Literal["both", "anilist_to_a365", "a365_to_anilist"] = "both",
        prune: bool = False,
        include_actions: Literal["none", "compact", "full"] = "compact",
        refresh_index: bool = False,
        sequential_progress: bool = True,
    ) -> dict[str, Any]:
        await self.app.ensure_ready()
        catalog_refresh: dict[str, Any] | None = None
        if refresh_index:
            catalog_refresh = await self.refresh_catalog_index()
        res = await self.app.sync_engine.sync(
            dry_run=dry_run,
            conflict_policy=conflict_policy,
            direction=direction,
            prune=prune,
            sequential_progress=sequential_progress,
        )
        out = format_sync_result(res, include_actions=include_actions)
        if catalog_refresh is not None:
            out["catalog_refresh"] = catalog_refresh
        return out

    # ----- 4. Planners & Stats -----

    async def find_watchable(self, **kwargs: Any) -> dict[str, Any]:
        await self.app.ensure_ready()
        return await self.app.watchability.find_watchable(**kwargs)

    async def release_radar(self, **kwargs: Any) -> dict[str, Any]:
        await self.app.ensure_ready()
        return await self.app.watchability.release_radar(**kwargs)

    async def audit_franchise(self, **kwargs: Any) -> dict[str, Any]:
        await self.app.ensure_ready()
        return await self.app.watchability.audit_franchise(**kwargs)

    async def get_watch_stats(self, *, anilist_username: str | None = None) -> dict[str, Any]:
        await self.app.ensure_ready()
        user = await self.app.anilist.get_user_statistics(user_name=anilist_username)
        stats = ((user.get("statistics") or {}).get("anime")) or {}
        prefs = await self.app.store.list_studio_prefs()
        cache = await self.app.store.get_stats()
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

    # ----- 5. Subtitles, FTS5 Quotes & Anki -----

    async def get_episode_subtitles(
        self,
        *,
        episode_number: int | None = 1,
        anilist_id: int | None = None,
        series_id: int | None = None,
        mal_id: int | None = None,
        query: str | None = None,
        primary_lang: Literal["subJa", "subEn", "subRu", "subUk"] = "subJa",
        secondary_lang: Literal["subRu", "subEn", "subJa", "subUk"] | None = None,
        translation_id: int | None = None,
        author_pattern: str | None = None,
        at_time: str | None = None,
        around_line: int | None = None,
        context_lines: int = 12,
        offset: int = 0,
        limit: int = 80,
        fetch_all: bool = False,
        path_only: bool = False,
        include_signs: bool = False,
        output_format: Literal["compact", "json"] = "compact",
    ) -> dict[str, Any]:
        await self.app.ensure_ready()
        if translation_id is not None and not any(
            v is not None for v in (anilist_id, series_id, mal_id, query)
        ):
            return await self.app.subtitles.get_episode_dialogue(
                series_id=None,
                anilist_id=None,
                episode_number=episode_number,
                primary_lang=primary_lang,
                secondary_lang=secondary_lang,
                translation_id=translation_id,
                author_pattern=author_pattern,
                at_time=at_time,
                around_line=around_line,
                context_lines=context_lines,
                offset=offset,
                limit=limit,
                fetch_all=fetch_all,
                path_only=path_only,
                include_signs=include_signs,
                output_format=output_format,
            )
        resolved = await self.app.resolver.resolve(
            anilist_id=anilist_id, series_id=series_id, mal_id=mal_id, query=query
        )
        if not resolved.series_id:
            raise NotFoundError("Could not map anime to an Anime365 series_id.")
        ep_num = (episode_number if episode_number is not None else 1) + resolved.episode_offset
        return await self.app.subtitles.get_episode_dialogue(
            series_id=resolved.series_id,
            anilist_id=resolved.anilist_id,
            episode_number=ep_num,
            primary_lang=primary_lang,
            secondary_lang=secondary_lang,
            translation_id=translation_id,
            author_pattern=author_pattern,
            at_time=at_time,
            around_line=around_line,
            context_lines=context_lines,
            offset=offset,
            limit=limit,
            fetch_all=fetch_all,
            path_only=path_only,
            include_signs=include_signs,
            output_format=output_format,
        )

    async def audit_episode_subtitles(
        self,
        *,
        episode_number: int | None = 1,
        anilist_id: int | None = None,
        series_id: int | None = None,
        mal_id: int | None = None,
        query: str | None = None,
        lang: Literal["subRu", "subEn", "subJa", "subUk"] = "subRu",
        ref_lang: Literal["subEn", "subJa", "subRu", "subUk"] | None = "subEn",
        translation_ids: list[int] | None = None,
        max_tracks: int = 12,
        gap_sec: int = 45,
        samples: int = 6,
    ) -> dict[str, Any]:
        await self.app.ensure_ready()
        if translation_ids and not any(
            v is not None for v in (anilist_id, series_id, mal_id, query)
        ):
            return await self.app.subtitles.audit_episode_subtitles(
                series_id=None,
                anilist_id=None,
                episode_number=episode_number,
                lang=lang,
                ref_lang=ref_lang,
                translation_ids=translation_ids,
                max_tracks=max_tracks,
                gap_sec=gap_sec,
                samples=samples,
            )
        resolved = await self.app.resolver.resolve(
            anilist_id=anilist_id, series_id=series_id, mal_id=mal_id, query=query
        )
        if not resolved.series_id:
            raise NotFoundError("Could not map anime to an Anime365 series_id.")
        ep_num = (
            None
            if (translation_ids and episode_number is None)
            else (episode_number if episode_number is not None else 1) + resolved.episode_offset
        )
        return await self.app.subtitles.audit_episode_subtitles(
            series_id=resolved.series_id,
            anilist_id=resolved.anilist_id,
            episode_number=ep_num,
            lang=lang,
            ref_lang=ref_lang,
            translation_ids=translation_ids,
            max_tracks=max_tracks,
            gap_sec=gap_sec,
            samples=samples,
        )

    async def index_subtitles(
        self,
        *,
        lang: Literal["subRu", "subEn", "subJa", "subUk"] = "subRu",
        anilist_id: int | None = None,
        series_id: int | None = None,
        query: str | None = None,
        from_list_status: Literal["COMPLETED", "CURRENT", "PLANNING"] | None = None,
        anilist_username: str | None = None,
        episode_start: int = 1,
        episodes_per_series: int = 3,
        author_pattern: str | None = None,
        all_translations: bool = False,
        max_series: int = 15,
    ) -> dict[str, Any]:
        await self.app.ensure_ready()
        targets: list[tuple[int, int | None]] = []

        if anilist_id is not None or series_id is not None or query is not None:
            res = await self.app.resolver.resolve(
                anilist_id=anilist_id, series_id=series_id, query=query
            )
            if not res.series_id:
                raise NotFoundError("Could not map anime to an Anime365 series_id.")
            targets.append((res.series_id, res.anilist_id))
        elif from_list_status is not None:
            if all_translations:
                raise ValidationError(
                    "`--all-translations` is only supported for a single anime (`--al`/`--a365`)."
                )
            entries = await self.app.anilist.get_user_lists(
                user_name=anilist_username, status=from_list_status
            )
            sample = entries[:max_series]
            res_map = await self.app.resolver.resolve_many_anilist(
                [(int(e["mediaId"]), (e.get("media") or {}).get("idMal")) for e in sample]
            )
            for e in sample:
                aid = int(e["mediaId"])
                res = res_map.get(aid)
                if res and res.series_id:
                    targets.append((res.series_id, aid))
        else:
            raise ValidationError("Specify `--al`, `--a365`, `query`, or `--from-list`.")

        indexed_episodes = 0
        translations_indexed = 0
        skipped_no_sub = 0
        errors: list[str] = []

        for sid, aid in targets:
            try:
                series = await self.app.a365.get_series_by_id(sid)
                main_eps = [
                    (ep_num, int(e.id))
                    for e in (series.episodes or [])
                    if (ep_num := parse_main_episode_int(e)) is not None and ep_num >= episode_start
                ]
                main_eps.sort(key=lambda x: x[0])
                chosen_eps = main_eps[:episodes_per_series]
                if not chosen_eps:
                    continue
                trs = await self.app.a365.get_translations_for_episodes(
                    [eid for _, eid in chosen_eps]
                )
                by_ep: dict[int, list[Any]] = {}
                for tr in trs:
                    if tr.episode_id:
                        by_ep.setdefault(int(tr.episode_id), []).append(tr)
                for ep_num, eid in chosen_eps:
                    candidates = self.app.subtitles.rank_subtitle_translations(
                        by_ep.get(eid) or [], lang_type=lang, author_pattern=author_pattern
                    )
                    if author_pattern:
                        candidates = [t for t in candidates if _author_matches(t, author_pattern)]
                    if not candidates:
                        skipped_no_sub += 1
                        continue

                    if all_translations:
                        ep_hits = 0
                        for tr in candidates[:5]:
                            was_cached = (
                                await self.app.store.get_subtitle_doc(int(tr.id)) is not None
                            )
                            try:
                                _, lines = await self.app.subtitles.ensure_indexed(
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
                            await self.app.store.get_subtitle_doc(int(candidates[0].id)) is not None
                        )
                        hit = await self.app.subtitles.ensure_first_available(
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

        stats = await self.app.store.get_stats()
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

    async def search_quotes(
        self,
        *,
        query: str,
        lang: Literal["subJa", "subEn", "subRu", "subUk"] | None = None,
        anilist_id: int | None = None,
        series_id: int | None = None,
        only_completed: bool = False,
        anilist_username: str | None = None,
        offset: int = 0,
        limit: int = 25,
        output_format: Literal["compact", "json"] = "compact",
    ) -> dict[str, Any]:
        await self.app.ensure_ready()
        al_ids: list[int] | None = [anilist_id] if anilist_id is not None else None
        s_ids: list[int] | None = [series_id] if series_id is not None else None

        if only_completed:
            completed = await self.app.anilist.get_user_lists(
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
                    "series": {},
                    "translations": {},
                    "matches": [],
                }

        res = await self.app.store.search_subtitle_fts(
            query,
            lang=lang,
            series_ids=s_ids,
            anilist_ids=al_ids,
            limit=limit,
            offset=offset,
        )
        if output_format == "compact":
            return format_quotes_compact(res)
        for m in res["matches"]:
            m["timestamp"] = format_ms(int(m["start_ms"]))
        return res

    async def analyze_immersion_difficulty(
        self,
        *,
        lang: Literal["subJa", "subEn"] = "subJa",
        anilist_id: int | None = None,
        series_id: int | None = None,
        query: str | None = None,
        episode_number: int = 1,
        rank_list_status: Literal["PLANNING", "CURRENT", "PAUSED"] | None = None,
        anilist_username: str | None = None,
        use_anki: bool = True,
        anki_deck: str | None = None,
        anki_fields: list[str] | None = None,
        max_series: int = 12,
    ) -> dict[str, Any]:
        await self.app.ensure_ready()
        anki_connected = False
        known_words: set[str] | None = None
        anki_note: str | None = None
        if use_anki:
            anki_connected, words, err = await self.app.subtitles.fetch_anki_known_words(
                deck_name=anki_deck, field_names=anki_fields, lang=lang
            )
            if anki_connected:
                known_words = words
            else:
                anki_note = (
                    f"AnkiConnect unavailable ({err}); returning standalone difficulty metrics."
                )

        targets: list[tuple[int, int | None, str | None]] = []
        if anilist_id is not None or series_id is not None or query is not None:
            res = await self.app.resolver.resolve(
                anilist_id=anilist_id, series_id=series_id, query=query
            )
            if not res.series_id:
                raise NotFoundError("Could not map anime to an Anime365 series_id.")
            targets.append((res.series_id, res.anilist_id, res.title))
        elif rank_list_status is not None:
            entries = await self.app.anilist.get_user_lists(
                user_name=anilist_username, status=rank_list_status
            )
            sample = entries[:max_series]
            res_map = await self.app.resolver.resolve_many_anilist(
                [(int(e["mediaId"]), (e.get("media") or {}).get("idMal")) for e in sample]
            )
            for e in sample:
                aid = int(e["mediaId"])
                res = res_map.get(aid)
                title = ((e.get("media") or {}).get("title") or {}).get("romaji")
                if res and res.series_id:
                    targets.append((res.series_id, aid, title))
        else:
            raise ValidationError("Specify `--al`, `--a365`, `query`, or `--rank-list`.")

        ranked: list[dict[str, Any]] = []
        missing_sub: list[dict[str, Any]] = []

        for sid, aid, title in targets:
            try:
                series = await self.app.a365.get_series_by_id(sid)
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
                trs = await self.app.a365.get_translations_for_episodes([int(ep.id)])
                candidates = self.app.subtitles.rank_subtitle_translations(trs, lang_type=lang)
                hit = await self.app.subtitles.ensure_first_available(
                    candidates, anilist_id=aid, episode_int=episode_number
                )
                if hit is None:
                    missing_sub.append({"anilist_id": aid, "series_id": sid, "title": title})
                    continue
                picked, doc, lines = hit
                metrics = self.app.subtitles.score_lines_difficulty(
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

    async def mine_anki_card(self, **kwargs: Any) -> dict[str, Any]:
        await self.app.ensure_ready()
        return await self.app.subtitles.mine_anki_card(**kwargs)

    # ----- 6. Playback, Stream URL & Audio Clip -----

    async def resolve_stream_or_play(
        self,
        *,
        episode_number: int | None = 1,
        anilist_id: int | None = None,
        series_id: int | None = None,
        mal_id: int | None = None,
        query: str | None = None,
        translation_id: int | None = None,
        translation_type: str | None = None,
        author_pattern: str | None = None,
        quality_type: Literal["bd", "tv", "dvd"] | None = None,
        min_height: int | None = None,
        secondary_sub_lang: Literal["subRu", "subEn", "subJa", "subUk"] | None = None,
        start_time: str | None = None,
        paused: bool = False,
        launch_player: Literal["none", "iina", "mpv", "browser"] = "none",
        include_streams: Literal["none", "summary", "best", "all"] = "none",
    ) -> dict[str, Any]:
        _validate_timestamp_arg(start_time)
        await self.app.ensure_ready()
        if translation_id is not None and not any(
            v is not None for v in (anilist_id, series_id, mal_id, query)
        ):
            return await self.app.watchability.resolve_stream_or_play(
                series_id=None,
                mal_id=None,
                anilist_id=None,
                episode_number=episode_number,
                translation_id=translation_id,
                translation_type=translation_type,
                author_pattern=author_pattern,
                quality_type=quality_type,
                min_height=min_height,
                secondary_sub_lang=secondary_sub_lang,
                start_time=start_time,
                paused=paused,
                launch_player=launch_player,
                include_streams=include_streams,
            )
        resolved = await self.app.resolver.resolve(
            anilist_id=anilist_id, series_id=series_id, mal_id=mal_id, query=query
        )
        if not resolved.series_id:
            raise NotFoundError("Could not map anime to an Anime365 series_id.")
        ep_num = (episode_number if episode_number is not None else 1) + resolved.episode_offset
        return await self.app.watchability.resolve_stream_or_play(
            series_id=resolved.series_id,
            mal_id=resolved.mal_id,
            anilist_id=resolved.anilist_id,
            episode_number=ep_num,
            translation_id=translation_id,
            translation_type=translation_type,
            author_pattern=author_pattern,
            quality_type=quality_type,
            min_height=min_height,
            secondary_sub_lang=secondary_sub_lang,
            start_time=start_time,
            paused=paused,
            launch_player=launch_player,
            include_streams=include_streams,
        )

    async def get_stream_url(
        self,
        *,
        episode_number: int | None = 1,
        anilist_id: int | None = None,
        series_id: int | None = None,
        mal_id: int | None = None,
        query: str | None = None,
        translation_id: int | None = None,
        translation_type: str | None = "raw",
        author_pattern: str | None = None,
        quality_type: Literal["bd", "tv", "dvd"] | None = None,
        lowest: bool = False,
        allow_multipart: bool = False,
    ) -> dict[str, Any]:
        await self.app.ensure_ready()
        if translation_id is not None and not any(
            v is not None for v in (anilist_id, series_id, mal_id, query)
        ):
            return await self.app.watchability.get_stream_url(
                series_id=None,
                episode_number=episode_number,
                anilist_id=None,
                translation_id=translation_id,
                translation_type=translation_type,
                author_pattern=author_pattern,
                quality_type=quality_type,
                lowest=lowest,
                allow_multipart=allow_multipart,
            )
        resolved = await self.app.resolver.resolve(
            anilist_id=anilist_id, series_id=series_id, mal_id=mal_id, query=query
        )
        if not resolved.series_id:
            raise NotFoundError("Could not map anime to an Anime365 series_id.")
        ep_num = (episode_number if episode_number is not None else 1) + resolved.episode_offset
        return await self.app.watchability.get_stream_url(
            series_id=resolved.series_id,
            episode_number=ep_num,
            anilist_id=resolved.anilist_id,
            translation_id=translation_id,
            translation_type=translation_type,
            author_pattern=author_pattern,
            quality_type=quality_type,
            lowest=lowest,
            allow_multipart=allow_multipart,
        )

    async def get_moment(
        self,
        moment: str,
        *,
        include_streams: Literal["none", "summary", "all"] = "summary",
    ) -> dict[str, Any]:
        """Resolve an Anime365 moment ID or URL to series, episode, and optional streams."""
        try:
            moment_id, preferred_origin = parse_moment_id(moment)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        await self.app.ensure_ready()
        raw = await self.app.a365.get_moment(
            moment_id,
            preferred_origin=preferred_origin,
            fetch_embed=(include_streams != "none"),
        )
        sid = raw.get("series_id")
        anilist_id: int | None = None
        mal_id: int | None = None
        if sid is not None:
            idx_row = await self.app.store.lookup_series_by_id(int(sid))
            if idx_row:
                anilist_id = idx_row.get("anilist_id")
                mal_id = idx_row.get("mal_id")
            if anilist_id is None and mal_id is not None:
                fribb_row = await self.app.store.lookup_fribb_by_mal(int(mal_id))
                if fribb_row:
                    anilist_id = fribb_row.get("anilist_id")

        out: dict[str, Any] = {
            "moment_id": raw["moment_id"],
            "title": raw.get("title"),
            "full_title": raw.get("full_title"),
            "series_id": sid,
            "anilist_id": anilist_id,
            "mal_id": mal_id,
            "series_title": raw.get("series_title"),
            "episode_id": raw.get("episode_id"),
            "episode_number": raw.get("episode_number"),
            "author": raw.get("author"),
            "upload_date": raw.get("upload_date"),
            "page_url": raw.get("page_url"),
            "embed_url": raw.get("embed_url"),
            "thumbnail_url": raw.get("thumbnail_url"),
            "video_width": raw.get("video_width"),
            "video_height": raw.get("video_height"),
            "download_heights": raw.get("download_heights") or [],
        }
        if include_streams == "summary":
            out["available_heights"] = raw.get("available_heights") or []
        elif include_streams == "all":
            out["available_heights"] = raw.get("available_heights") or []
            out["streams"] = raw.get("streams") or []
        return out

    async def extract_audio_clip(
        self,
        *,
        episode_number: int | None = 1,
        start_time: str,
        duration_sec: float = 12.0,
        anilist_id: int | None = None,
        series_id: int | None = None,
        mal_id: int | None = None,
        query: str | None = None,
        translation_id: int | None = None,
        translation_type: str | None = "raw",
        author_pattern: str | None = None,
        quality_type: Literal["bd", "tv", "dvd"] | None = None,
        output_path: str | None = None,
    ) -> dict[str, Any]:
        _validate_timestamp_arg(start_time)
        await self.app.ensure_ready()
        if translation_id is not None and not any(
            v is not None for v in (anilist_id, series_id, mal_id, query)
        ):
            return await self.app.watchability.extract_audio_clip(
                series_id=None,
                episode_number=episode_number,
                start_time=start_time,
                duration_sec=duration_sec,
                anilist_id=None,
                translation_id=translation_id,
                translation_type=translation_type,
                author_pattern=author_pattern,
                quality_type=quality_type,
                output_path=output_path,
            )
        resolved = await self.app.resolver.resolve(
            anilist_id=anilist_id, series_id=series_id, mal_id=mal_id, query=query
        )
        if not resolved.series_id:
            raise NotFoundError("Could not map anime to an Anime365 series_id.")
        ep_num = (episode_number if episode_number is not None else 1) + resolved.episode_offset
        return await self.app.watchability.extract_audio_clip(
            series_id=resolved.series_id,
            episode_number=ep_num,
            start_time=start_time,
            duration_sec=duration_sec,
            anilist_id=resolved.anilist_id,
            translation_id=translation_id,
            translation_type=translation_type,
            author_pattern=author_pattern,
            quality_type=quality_type,
            output_path=output_path,
        )

    async def extract_frames(
        self,
        *,
        episode_number: int | None = 1,
        start_time: str = "00:00",
        duration_sec: float = 30.0,
        fps: float = 1.0,
        single: bool = False,
        tile_width: int = 320,
        max_frames: int = 36,
        lowest: bool | None = None,
        anilist_id: int | None = None,
        series_id: int | None = None,
        mal_id: int | None = None,
        query: str | None = None,
        translation_id: int | None = None,
        translation_type: str | None = "raw",
        author_pattern: str | None = None,
        quality_type: Literal["bd", "tv", "dvd"] | None = None,
        output_path: str | None = None,
    ) -> dict[str, Any]:
        _validate_timestamp_arg(start_time)
        await self.app.ensure_ready()
        if translation_id is not None and not any(
            v is not None for v in (anilist_id, series_id, mal_id, query)
        ):
            return await self.app.watchability.extract_frames(
                series_id=None,
                episode_number=episode_number,
                start_time=start_time,
                duration_sec=duration_sec,
                fps=fps,
                single=single,
                tile_width=tile_width,
                max_frames=max_frames,
                lowest=lowest,
                anilist_id=None,
                translation_id=translation_id,
                translation_type=translation_type,
                author_pattern=author_pattern,
                quality_type=quality_type,
                output_path=output_path,
            )
        resolved = await self.app.resolver.resolve(
            anilist_id=anilist_id, series_id=series_id, mal_id=mal_id, query=query
        )
        if not resolved.series_id:
            raise NotFoundError("Could not map anime to an Anime365 series_id.")
        ep_num = (episode_number if episode_number is not None else 1) + resolved.episode_offset
        return await self.app.watchability.extract_frames(
            series_id=resolved.series_id,
            episode_number=ep_num,
            start_time=start_time,
            duration_sec=duration_sec,
            fps=fps,
            single=single,
            tile_width=tile_width,
            max_frames=max_frames,
            lowest=lowest,
            anilist_id=resolved.anilist_id,
            translation_id=translation_id,
            translation_type=translation_type,
            author_pattern=author_pattern,
            quality_type=quality_type,
            output_path=output_path,
        )
