# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""Cross-platform watchability matrix, release radar, franchise audit, and playback."""

from __future__ import annotations

import asyncio
import math
import os
import shutil
import statistics
import subprocess
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from anime365_cli.anilist_client import AniListClient
from anime365_cli.anime365_client import (
    Anime365Client,
    Series,
    Translation,
    author_exact_match,
    author_matches_text,
    parse_main_episode_int,
)
from anime365_cli.config import Settings
from anime365_cli.db import Store, select_studio_pref
from anime365_cli.resolver import IdResolver
from anime365_cli.subtitles import SubtitleEngine, format_ms, parse_timestamp_to_ms

CACHE_TTL_AIRING = 15 * 60
CACHE_TTL_FINISHED_BD = 7 * 86400
CACHE_TTL_FINISHED_TV = 24 * 3600
MAX_FULL_MATRIX_EPISODES = 120
MATRIX_CACHE_VERSION = 2


def _format_episode_ranges(ep_nums: list[int]) -> str:
    """Compress sorted unique episode ints into compact ranges like '1-12,14,16-24'."""
    if not ep_nums:
        return ""
    ordered = sorted(set(ep_nums))
    parts: list[str] = []
    start = prev = ordered[0]
    for num in ordered[1:]:
        if num == prev + 1:
            prev = num
            continue
        parts.append(f"{start}-{prev}" if start != prev else str(start))
        start = prev = num
    parts.append(f"{start}-{prev}" if start != prev else str(start))
    return ",".join(parts)


def _merge_studio_pref(
    pref: dict[str, Any] | None,
    *,
    translation_type: str | None = None,
    author_pattern: str | None = None,
    quality_type: str | None = None,
    min_height: int | None = None,
) -> tuple[str | None, str | None, str | None, int | None]:
    """Merge explicit filters with studio pref without leaking author across types."""
    pref_type = pref.get("translation_type") if pref else None
    type_overridden = bool(translation_type and pref_type and translation_type != pref_type)
    use_type = translation_type or pref_type
    use_author = (
        author_pattern
        if author_pattern is not None
        else (None if type_overridden else (pref.get("author_pattern") if pref else None))
    )
    use_qual = quality_type or (pref.get("quality_type") if pref else None)
    use_height = min_height or (pref.get("min_height") if pref else None)
    return use_type, use_author, use_qual, use_height


def _author_matches(tr: Translation, pattern: str | None) -> bool:
    return author_matches_text(tr.authors_summary, tr.authors_list, pattern)


def _select_ranked_translations(
    translations: list[Translation],
    *,
    use_type: str | None,
    use_author: str | None,
    use_qual: str | None,
    use_height: int | None = None,
    allow_fallback: bool = True,
    explicit_type: bool = False,
) -> tuple[list[Translation], list[str]]:
    """Filter and rank active translations with progressive fallback that preserves type.

    When `allow_fallback` is True and exact `(type, author, quality)` has no matches,
    constraints are relaxed progressively instead of nuking all filters at once:
      1. Drop `quality` (keep `type` + `author`).
      2. Drop `author` (keep `type` + `quality`).
      3. Drop `author` and `quality` (keep `type`).
      4. Drop `type` ONLY if `type` was inherited from a preference (`not explicit_type`).
    """
    active = [t for t in translations if t.is_active != 0]
    if not active:
        return [], []

    def _match(t_type: str | None, t_author: str | None, t_qual: str | None) -> list[Translation]:
        return [
            t
            for t in active
            if (not t_type or t.type == t_type)
            and (not t_qual or t.quality_type == t_qual)
            and _author_matches(t, t_author)
        ]

    dropped: list[str] = []
    filtered = _match(use_type, use_author, use_qual)

    if not filtered and allow_fallback:
        steps: list[tuple[str | None, str | None, str | None, list[str]]] = []
        if use_qual:
            steps.append((use_type, use_author, None, ["quality"]))
        if use_author:
            steps.append((use_type, None, use_qual, ["author"]))
        if use_author and use_qual:
            steps.append((use_type, None, None, ["author", "quality"]))
        if use_type and not explicit_type:
            all_dropped = [
                name
                for name, val in (
                    ("type", use_type),
                    ("author", use_author),
                    ("quality", use_qual),
                )
                if val
            ]
            steps.append((None, None, None, all_dropped))

        for step_type, step_author, step_qual, step_dropped in steps:
            cand = _match(step_type, step_author, step_qual)
            if cand:
                filtered = cand
                dropped = step_dropped
                break

    filtered.sort(
        key=lambda t: (
            1
            if (use_author and author_exact_match(t.authors_summary, t.authors_list, use_author))
            else 0,
            1 if (use_qual and t.quality_type == use_qual) else 0,
            1 if t.quality_type == "bd" else 0,
            1 if (use_height and int(t.height or 0) >= use_height) else 0,
            int(t.height or 0),
            int(t.priority or 0),
        ),
        reverse=True,
    )
    return filtered, dropped


def _parse_iso_ts(raw: str | None) -> int | None:
    if not raw:
        return None
    s = raw.strip()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return int(dt.timestamp())
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                dt = datetime.strptime(s, fmt).replace(tzinfo=UTC)
                return int(dt.timestamp())
            except ValueError:
                continue
        return None


def _format_mpv_seconds(sec: float) -> str:
    formatted = f"{max(0.0, float(sec)):.3f}".rstrip("0").rstrip(".")
    return formatted or "0"


def _build_player_cmd(
    player: Literal["iina", "mpv"],
    binary: str,
    urls: list[str],
    *,
    primary_sub_path: str | None = None,
    secondary_sub_path: str | None = None,
    start_sec: float | None = None,
    paused: bool = False,
) -> list[str]:
    """Build local IINA/mpv argv with explicit subs and optional start/pause flags."""
    subs: list[str] = []
    if primary_sub_path:
        subs.append(primary_sub_path)
    if secondary_sub_path and secondary_sub_path not in subs:
        subs.append(secondary_sub_path)

    if player == "iina":
        cmd = [binary, "--no-stdin"]
        if subs:
            # IINA forwards --mpv-* via mpv_set_property_string, which rejects
            # CLI-only list suffixes like sub-files-append (-3 property not found).
            cmd.append(f"--mpv-sub-files={os.pathsep.join(subs)}")
            cmd.append("--mpv-sid=1")
        if len(subs) >= 2:
            cmd.append("--mpv-secondary-sid=2")
        if start_sec is not None:
            # Disable resume-playback so watch_later never overrides explicit --mpv-start.
            cmd.append("--mpv-resume-playback=no")
            cmd.append(f"--mpv-start={_format_mpv_seconds(start_sec)}")
        if paused:
            # IINA's PlayerCore unconditionally unpauses after load unless pauseWhenOpen is true;
            # Cocoa NSArgumentDomain (-pauseWhenOpen YES) overrides it in-memory for this launch.
            cmd.extend(["-pauseWhenOpen", "YES", "--mpv-pause=yes"])
        cmd.extend(urls)
        return cmd

    cmd = [binary]
    for sub_path in subs:
        cmd.append(f"--sub-file={sub_path}")
    if len(subs) >= 1:
        cmd.append("--sid=1")
    if len(subs) >= 2:
        cmd.append("--secondary-sid=2")
    if start_sec is not None:
        cmd.append("--no-resume-playback")
        cmd.append(f"--start={_format_mpv_seconds(start_sec)}")
    if paused:
        cmd.append("--pause=yes")
    cmd.extend(urls)
    return cmd


class WatchabilityEngine:
    """Intelligence layer combining AniList metadata/lists with Anime365 releases."""

    def __init__(
        self,
        settings: Settings,
        store: Store,
        a365: Anime365Client,
        anilist: AniListClient,
        resolver: IdResolver,
        subtitles: SubtitleEngine,
    ) -> None:
        self.settings = settings
        self.store = store
        self.a365 = a365
        self.anilist = anilist
        self.resolver = resolver
        self.subtitles = subtitles

    async def get_series_release_matrix(
        self,
        series_id: int,
        *,
        force_refresh: bool = False,
        series: Series | None = None,
    ) -> dict[str, Any]:
        """Return cached per-episode release summary for one Anime365 series."""
        if not force_refresh:
            cached = await self.store.get_translation_cache(
                series_id, max_age_seconds=CACHE_TTL_FINISHED_BD
            )
            if cached and cached.get("matrix_version") == MATRIX_CACHE_VERSION:
                ttl = (
                    CACHE_TTL_AIRING
                    if cached.get("is_airing")
                    else (CACHE_TTL_FINISHED_BD if cached.get("has_bd") else CACHE_TTL_FINISHED_TV)
                )
                if int(time.time()) - int(cached.get("checked_at", 0)) <= ttl:
                    return cached

        if series is None:
            series = await self.a365.get_series_by_id(
                series_id, fields=["id", "isAiring", "episodes"]
            )
        main_eps: list[tuple[int, int]] = []
        for ep in series.episodes or []:
            ep_num = parse_main_episode_int(ep)
            if ep_num is not None:
                main_eps.append((ep_num, int(ep.id)))
        main_eps.sort(key=lambda item: item[0])

        sampled = len(main_eps) > MAX_FULL_MATRIX_EPISODES
        if sampled:
            mid_start = max(15, len(main_eps) // 2 - 5)
            fetch_eps = list(
                dict.fromkeys(
                    [
                        *main_eps[:15],
                        *main_eps[mid_start : mid_start + 10],
                        *main_eps[-15:],
                    ]
                )
            )
        else:
            fetch_eps = main_eps

        ep_id_to_num = {eid: num for num, eid in fetch_eps}
        translations = await self.a365.get_translations_for_episodes([eid for _, eid in fetch_eps])

        per_episode: dict[int, list[dict[str, Any]]] = {num: [] for num, _ in fetch_eps}
        type_ep_sets: dict[str, set[int]] = {}
        bd_eps: set[int] = set()
        studio_ep_sets: dict[str, set[int]] = {}

        for tr in translations:
            if tr.is_active == 0 or tr.episode_id is None:
                continue
            ep_num = ep_id_to_num.get(int(tr.episode_id))
            if ep_num is None:
                continue
            t_type = str(tr.type or "unknown")
            type_ep_sets.setdefault(t_type, set()).add(ep_num)
            if tr.quality_type == "bd":
                bd_eps.add(ep_num)
            authors = tr.authors_summary or ""
            if authors:
                studio_ep_sets.setdefault(f"{t_type}:{authors}", set()).add(ep_num)
            per_episode[ep_num].append(
                {
                    "id": int(tr.id),
                    "type": t_type,
                    "quality_type": tr.quality_type,
                    "height": tr.height,
                    "authors": authors,
                    "authors_list": tr.authors_list or [],
                    "added_at": tr.added_date_time,
                    "url": tr.url,
                }
            )

        top_studios = sorted(
            [
                {
                    "type": key.split(":", 1)[0],
                    "authors": key.split(":", 1)[1],
                    "episodes_covered": len(ep_set),
                }
                for key, ep_set in studio_ep_sets.items()
            ],
            key=lambda x: x["episodes_covered"],
            reverse=True,
        )[:20]

        payload = {
            "matrix_version": MATRIX_CACHE_VERSION,
            "series_id": series_id,
            "is_airing": bool(series.is_airing),
            "total_main_episodes": len(main_eps),
            "sampled": sampled,
            "sampled_episodes_count": len(fetch_eps),
            "episode_numbers": [num for num, _ in fetch_eps],
            "has_bd": len(bd_eps) > 0,
            "bd_episodes_count": len(bd_eps),
            "coverage_by_type": {k: len(v) for k, v in sorted(type_ep_sets.items())},
            "top_studios": top_studios,
            "per_episode": {str(k): v for k, v in per_episode.items()},
            "checked_at": int(time.time()),
        }
        await self.store.set_translation_cache(series_id, payload, is_airing=bool(series.is_airing))
        return payload

    async def _prefetch_release_matrices(
        self, series_ids: list[int], *, concurrency: int = 4
    ) -> dict[int, dict[str, Any]]:
        unique = list(dict.fromkeys(series_ids))
        if not unique:
            return {}
        sem = asyncio.Semaphore(max(1, concurrency))
        matrices: dict[int, dict[str, Any]] = {}

        async def _one(sid: int) -> None:
            async with sem:
                try:
                    matrices[sid] = await self.get_series_release_matrix(sid)
                except Exception:
                    return

        await asyncio.gather(*(_one(sid) for sid in unique))
        return matrices

    async def get_episode_releases(
        self,
        *,
        series_id: int,
        mal_id: int | None,
        episode_number: int,
        translation_type: str | None = None,
        quality_type: str | None = None,
        author_pattern: str | None = None,
        include_aniskip: bool = True,
        compact: bool = True,
        max_per_type: int | None = None,
    ) -> dict[str, Any]:
        """Grouped translation breakdown for one episode + public sub links + AniSkip."""
        series = await self.a365.get_series_by_id(series_id)
        ep = next(
            (e for e in (series.episodes or []) if parse_main_episode_int(e) == episode_number),
            None,
        )
        if ep is None:
            avail = sorted(
                num
                for e in (series.episodes or [])
                if (num := parse_main_episode_int(e)) is not None
            )
            raise ValueError(
                f"Episode {episode_number} not found on series {series_id}. "
                f"Available main episodes: {avail[:30]}"
            )

        translations = await self.a365.get_translations_for_episodes([int(ep.id)])
        grouped: dict[str, list[dict[str, Any]]] = {}
        matched_count = 0

        for tr in translations:
            if tr.is_active == 0:
                continue
            if translation_type and tr.type != translation_type:
                continue
            if quality_type and tr.quality_type != quality_type:
                continue
            if author_pattern and not _author_matches(tr, author_pattern):
                continue

            t_type = str(tr.type or "unknown")
            is_softsub = t_type.startswith("sub")
            if compact:
                item: dict[str, Any] = {
                    "id": int(tr.id),
                    "q": tr.quality_type,
                    "h": tr.height,
                    "authors": tr.authors_summary,
                    "watch_url": tr.url,
                }
                if tr.duration is not None and tr.duration > 0:
                    item["dur"] = round(float(tr.duration))
            else:
                item = {
                    "translation_id": int(tr.id),
                    "type": t_type,
                    "quality_type": tr.quality_type,
                    "height": tr.height,
                    "width": tr.width,
                    "duration_s": (
                        round(float(tr.duration), 2) if tr.duration is not None else None
                    ),
                    "authors": tr.authors_summary,
                    "authors_list": tr.authors_list or [],
                    "added_date_time": tr.added_date_time,
                    "watch_url": tr.url,
                    "public_ass_url": (
                        self.a365.public_subtitle_url(int(tr.id), "ass") if is_softsub else None
                    ),
                    "public_vtt_url": (
                        self.a365.public_subtitle_url(int(tr.id), "vtt") if is_softsub else None
                    ),
                }
            grouped.setdefault(t_type, []).append(item)
            matched_count += 1

        # Sort each group: BD first, then highest resolution.
        q_key = "q" if compact else "quality_type"
        h_key = "h" if compact else "height"
        for items in grouped.values():
            items.sort(
                key=lambda x: (
                    1 if x[q_key] == "bd" else 0,
                    int(x[h_key] or 0),
                ),
                reverse=True,
            )

        group_totals = {k: len(v) for k, v in grouped.items()}
        cap = (
            max_per_type
            if max_per_type is not None
            else ((25 if translation_type else 8) if compact else None)
        )
        truncated_groups: dict[str, int] = {}
        if cap is not None:
            for k, items in grouped.items():
                if len(items) > cap:
                    truncated_groups[k] = len(items) - cap
                    grouped[k] = items[:cap]

        aniskip = (
            await self.subtitles.get_aniskip_times(mal_id, episode_number)
            if (include_aniskip and mal_id)
            else []
        )

        out: dict[str, Any] = {
            "series_id": series_id,
            "mal_id": mal_id,
            "episode_id": int(ep.id),
            "episode_number": episode_number,
            "episode_title": ep.episode_title,
            "total_translations": matched_count,
            "types_available": sorted(grouped.keys()),
            "group_totals": group_totals,
            "groups": grouped,
            "aniskip": aniskip,
        }
        if truncated_groups:
            out["truncated_groups"] = truncated_groups
        return out

    async def get_series_coverage(
        self,
        *,
        series_id: int,
        anilist_id: int | None = None,
        title: str | None = None,
        translation_type: str | None = None,
        quality_type: str | None = None,
        author_pattern: str | None = None,
        full_scan: bool = False,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Per-author episode coverage, ranges, qualities, and sample tids in one call."""
        if full_scan:
            series = await self.a365.get_series_by_id(
                series_id, fields=["id", "isAiring", "episodes", "titles"]
            )
            if not title and series.titles:
                title = series.titles.romaji or series.titles.en or series.titles.ru
            main_eps = sorted(
                (
                    (ep_num, int(ep.id))
                    for ep in (series.episodes or [])
                    if (ep_num := parse_main_episode_int(ep)) is not None
                ),
                key=lambda item: item[0],
            )
            ep_id_to_num = {eid: num for num, eid in main_eps}
            tr_kwargs: dict[str, Any] = {}
            if translation_type:
                tr_kwargs["translation_type"] = translation_type
            if quality_type:
                tr_kwargs["quality_type"] = quality_type
            translations = await self.a365.get_translations_for_episodes(
                [eid for _, eid in main_eps],
                **tr_kwargs,
            )
            per_ep: dict[str, list[dict[str, Any]]] = {str(num): [] for num, _ in main_eps}
            for tr in translations:
                if tr.is_active == 0 or tr.episode_id is None:
                    continue
                ep_num = ep_id_to_num.get(int(tr.episode_id))
                if ep_num is None:
                    continue
                per_ep[str(ep_num)].append(
                    {
                        "id": int(tr.id),
                        "type": str(tr.type or "unknown"),
                        "quality_type": tr.quality_type,
                        "height": tr.height,
                        "authors": tr.authors_summary or "",
                        "authors_list": tr.authors_list or [],
                    }
                )
            total_eps = len(main_eps)
            sampled = False
            sampled_count = total_eps
        else:
            matrix = await self.get_series_release_matrix(series_id, force_refresh=force_refresh)
            per_ep = matrix.get("per_episode") or {}
            total_eps = int(matrix.get("total_main_episodes") or len(per_ep))
            sampled = bool(matrix.get("sampled"))
            sampled_count = int(matrix.get("sampled_episodes_count") or len(per_ep))

        # Aggregate by (type, authors) -> episode -> best (rank, tid, quality, height)
        by_group: dict[tuple[str, str], dict[int, tuple[tuple[int, int], int, str, int]]] = {}
        for ep_str, trs in per_ep.items():
            ep_num = int(ep_str)
            for tr in trs:
                t_type = str(tr.get("type") or "unknown")
                if translation_type and t_type != translation_type:
                    continue
                q_type = str(tr.get("quality_type") or "unknown")
                if quality_type and q_type != quality_type:
                    continue
                authors = str(tr.get("authors") or "(unknown)")
                if author_pattern and not author_matches_text(
                    tr.get("authors"), tr.get("authors_list"), author_pattern
                ):
                    continue
                h = int(tr.get("height") or 0)
                rank = (1 if q_type == "bd" else 0, h)
                ep_map = by_group.setdefault((t_type, authors), {})
                prev = ep_map.get(ep_num)
                if prev is None or rank > prev[0]:
                    ep_map[ep_num] = (rank, int(tr["id"]), q_type, h)

        denom = sampled_count if sampled else total_eps
        authors_rows: list[dict[str, Any]] = []
        for (t_type, authors), ep_map in by_group.items():
            ep_nums = sorted(ep_map.keys())
            qual_counts = Counter(ep_map[e][2] for e in ep_nums)
            max_h = max((ep_map[e][3] for e in ep_nums), default=0)
            sample_eps = list(dict.fromkeys([ep_nums[0], ep_nums[len(ep_nums) // 2], ep_nums[-1]]))
            sample_tids = {str(e): ep_map[e][1] for e in sample_eps}
            authors_rows.append(
                {
                    "type": t_type,
                    "authors": authors,
                    "episodes_covered": len(ep_nums),
                    "coverage_pct": round(100.0 * len(ep_nums) / denom, 1) if denom else 0.0,
                    "ranges": _format_episode_ranges(ep_nums),
                    "qualities": dict(sorted(qual_counts.items())),
                    "max_height": max_h,
                    "sample_tids": sample_tids,
                }
            )

        authors_rows.sort(
            key=lambda x: (
                int(x["episodes_covered"]),
                int(x["qualities"].get("bd", 0)),
                int(x["max_height"]),
                x["authors"],
            ),
            reverse=True,
        )
        return {
            "series_id": series_id,
            "anilist_id": anilist_id,
            "title": title,
            "total_episodes": total_eps,
            "sampled": sampled,
            "sampled_episodes_count": sampled_count,
            "filter": {
                "type": translation_type,
                "quality": quality_type,
                "author": author_pattern,
            },
            "authors_count": len(authors_rows),
            "authors": authors_rows,
        }

    async def find_watchable(
        self,
        *,
        list_status: Literal["PLANNING", "CURRENT", "PAUSED", "ALL"] = "PLANNING",
        anilist_username: str | None = None,
        translation_type: str | None = None,
        author_pattern: str | None = None,
        quality_type: Literal["bd", "tv", "dvd"] | None = None,
        min_height: int | None = None,
        binge_ready: bool = False,
        genres: list[str] | None = None,
        tags: list[str] | None = None,
        media_format: str | None = None,
        max_episodes: int | None = None,
        min_score: int | None = None,
        max_candidates: int = 35,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Cross-join AniList lists with real Anime365 dub/sub/BD readiness."""
        user_id, user_name = await self.anilist.resolve_user_identity(user_name=anilist_username)
        al_status = None if list_status == "ALL" else list_status
        entries = await self.anilist.get_user_lists(
            user_id=user_id, user_name=user_name, status=al_status
        )

        # Fallback to global studio pref if caller omitted filter criteria.
        global_pref = await self.store.get_studio_pref("global")

        genres_l = {g.lower() for g in genres} if genres else None
        tags_l = {t.lower() for t in tags} if tags else None

        filtered: list[dict[str, Any]] = []
        for entry in entries:
            media = entry.get("media") or {}
            if media_format and (media.get("format") or "").upper() != media_format.upper():
                continue
            eps = media.get("episodes")
            if max_episodes is not None and (eps is None or int(eps) > max_episodes):
                continue
            avg_score = media.get("averageScore") or 0
            if min_score is not None and int(avg_score) < min_score:
                continue
            if genres_l:
                m_genres = {g.lower() for g in (media.get("genres") or [])}
                if not genres_l.issubset(m_genres):
                    continue
            if tags_l:
                m_tags = {
                    str(t.get("name") or "").lower()
                    for t in (media.get("tags") or [])
                    if not t.get("isMediaSpoiler") and int(t.get("rank") or 0) >= 50
                }
                if not tags_l.issubset(m_tags):
                    continue
            filtered.append(entry)

        # Prioritize AniList priority + averageScore so bounded scan checks top picks first.
        filtered.sort(
            key=lambda e: (
                int(e.get("priority") or 0),
                int((e.get("media") or {}).get("averageScore") or 0),
            ),
            reverse=True,
        )
        candidates = filtered[: max(1, min(max_candidates, 80))]
        resolved_map = await self.resolver.resolve_many_anilist(
            [(int(e["mediaId"]), (e.get("media") or {}).get("idMal")) for e in candidates]
        )
        candidate_sids = [
            res.series_id
            for entry in candidates
            if (res := resolved_map.get(int(entry["mediaId"]))) and res.series_id
        ]
        matrices = await self._prefetch_release_matrices(candidate_sids)

        matches: list[dict[str, Any]] = []
        for entry in candidates:
            aid = int(entry["mediaId"])
            media = entry.get("media") or {}
            res = resolved_map.get(aid)
            if not res or not res.series_id:
                continue

            # Per-series studio pref overrides global pref if caller didn't pass explicit filter.
            series_pref = await self.store.resolve_studio_pref(
                anilist_id=aid, series_id=res.series_id
            )
            ep_prefs = await self.store.list_episode_studio_prefs(
                anilist_id=aid, series_id=res.series_id
            )
            pref_pool = [
                *ep_prefs,
                *([series_pref] if series_pref else []),
                *([global_pref] if global_pref else []),
            ]
            use_type, use_author, use_qual, use_height = _merge_studio_pref(
                series_pref or global_pref,
                translation_type=translation_type,
                author_pattern=author_pattern,
                quality_type=quality_type,
                min_height=min_height,
            )

            matrix = matrices.get(res.series_id)
            if not matrix:
                continue
            per_ep = matrix.get("per_episode") or {}
            matching_eps: list[int] = []
            matched_studios: set[str] = set()

            for ep_str, trs in per_ep.items():
                ep_num = int(ep_str)
                if ep_prefs:
                    ep_pref = select_studio_pref(
                        pref_pool,
                        anilist_id=aid,
                        series_id=res.series_id,
                        episode_number=ep_num,
                    )
                    ep_type, ep_author, ep_qual, ep_height = _merge_studio_pref(
                        ep_pref,
                        translation_type=translation_type,
                        author_pattern=author_pattern,
                        quality_type=quality_type,
                        min_height=min_height,
                    )
                else:
                    ep_type, ep_author, ep_qual, ep_height = (
                        use_type,
                        use_author,
                        use_qual,
                        use_height,
                    )
                ep_hit = False
                for tr in trs:
                    if ep_type and tr["type"] != ep_type:
                        continue
                    if ep_qual and tr["quality_type"] != ep_qual:
                        continue
                    if ep_height and int(tr["height"] or 0) < ep_height:
                        continue
                    if ep_author and not author_matches_text(
                        tr.get("authors"), tr.get("authors_list"), ep_author
                    ):
                        continue
                    ep_hit = True
                    if tr["authors"]:
                        matched_studios.add(tr["authors"])
                if ep_hit:
                    matching_eps.append(ep_num)

            expected_eps = media.get("episodes") or matrix.get("total_main_episodes") or 0
            is_sampled = bool(matrix.get("sampled"))
            sampled_count = int(matrix.get("sampled_episodes_count") or len(per_ep))
            full_coverage = (
                len(matching_eps) >= sampled_count > 0
                if is_sampled
                else (expected_eps > 0 and len(matching_eps) >= expected_eps)
            )
            is_binge_ready = full_coverage and (
                media.get("status") == "FINISHED" or not matrix.get("is_airing")
            )
            if not matching_eps:
                continue
            if binge_ready and not is_binge_ready:
                continue

            progress = int(entry.get("progress") or 0)
            unwatched_ready = [ep for ep in sorted(matching_eps) if ep > progress]
            match_row: dict[str, Any] = {
                "anilist_id": aid,
                "series_id": res.series_id,
                "mal_id": res.mal_id,
                "title": (media.get("title") or {}).get("romaji"),
                "title_en": (media.get("title") or {}).get("english"),
                "anilist_status": entry.get("status"),
                "media_status": media.get("status"),
                "format": media.get("format"),
                "average_score": media.get("averageScore"),
                "episodes_total": expected_eps,
                "my_progress": progress,
                "matching_episodes_count": len(matching_eps),
                "unwatched_ready_episodes": unwatched_ready[:15],
                "binge_ready": is_binge_ready,
                "has_bd": matrix.get("has_bd"),
                "bd_episodes_count": matrix.get("bd_episodes_count"),
                "coverage_by_type": matrix.get("coverage_by_type"),
                "matched_studios": sorted(matched_studios)[:8],
                "applied_filter": {
                    "type": use_type,
                    "author": use_author,
                    "quality": use_qual,
                    "min_height": use_height,
                },
            }
            if is_sampled:
                match_row["sampled"] = True
                match_row["sampled_episodes_count"] = sampled_count
            matches.append(match_row)
            if len(matches) >= limit:
                break

        return {
            "total_list_entries": len(entries),
            "after_anilist_filters": len(filtered),
            "candidates_inspected": len(candidates),
            "truncated_candidates": len(filtered) > len(candidates),
            "matches_count": len(matches),
            "matches": matches,
        }

    async def release_radar(
        self,
        *,
        anilist_username: str | None = None,
        check_bd_upgrades: bool = True,
        recent_feed_limit: int = 120,
    ) -> dict[str, Any]:
        """3-stage ongoing pipeline + studio delay ETAs + BD upgrade alerts + recent drops."""
        user_id, user_name = await self.anilist.resolve_user_identity(user_name=anilist_username)
        all_entries = await self.anilist.get_user_lists(user_id=user_id, user_name=user_name)
        current_entries = [e for e in all_entries if e.get("status") in {"CURRENT", "REPEATING"}]
        planning_paused = [e for e in all_entries if e.get("status") in {"PLANNING", "PAUSED"}]

        # Resolve CURRENT + recent feed targets.
        res_current = await self.resolver.resolve_many_anilist(
            [(int(e["mediaId"]), (e.get("media") or {}).get("idMal")) for e in current_entries]
        )

        # Fetch past airing timestamps for airing shows to compute broadcast-to-release lag.
        airing_al_ids = [
            int(e["mediaId"])
            for e in current_entries
            if (e.get("media") or {}).get("status") == "RELEASING"
        ]
        schedules_by_media: dict[int, dict[int, int]] = {}
        if airing_al_ids:
            scheds = await self.anilist.get_airing_schedules(
                media_ids=airing_al_ids[:50], not_yet_aired=False
            )
            for s in scheds:
                schedules_by_media.setdefault(int(s["mediaId"]), {})[int(s["episode"])] = int(
                    s["airingAt"]
                )

        current_sids = [
            res.series_id
            for entry in current_entries
            if (res := res_current.get(int(entry["mediaId"]))) and res.series_id
        ]
        current_matrices = await self._prefetch_release_matrices(current_sids)

        ongoing_pipeline: list[dict[str, Any]] = []
        now = int(time.time())

        for entry in current_entries:
            aid = int(entry["mediaId"])
            media = entry.get("media") or {}
            res = res_current.get(aid)
            progress = int(entry.get("progress") or 0)
            next_airing = media.get("nextAiringEpisode")
            jp_aired_ep = (
                int(next_airing["episode"]) - 1
                if next_airing and next_airing.get("episode")
                else media.get("episodes")
            )

            item: dict[str, Any] = {
                "anilist_id": aid,
                "series_id": res.series_id if res else None,
                "title": (media.get("title") or {}).get("romaji"),
                "media_status": media.get("status"),
                "my_progress": progress,
                "jp_aired_episode": jp_aired_ep,
                "next_jp_airing_in_hours": (
                    round(int(next_airing["timeUntilAiring"]) / 3600.0, 1)
                    if next_airing and next_airing.get("timeUntilAiring") is not None
                    else None
                ),
            }

            if res and res.series_id and res.series_id in current_matrices:
                pref = await self.store.resolve_studio_pref(anilist_id=aid, series_id=res.series_id)
                ep_prefs = await self.store.list_episode_studio_prefs(
                    anilist_id=aid, series_id=res.series_id
                )
                pref_pool = [*ep_prefs, *([pref] if pref else [])]
                matrix = current_matrices[res.series_id]
                per_ep = matrix.get("per_episode") or {}

                raw_or_en_max = 0
                pref_max = 0
                lag_hours: list[float] = []
                media_sched = schedules_by_media.get(aid) or {}

                for ep_str, trs in per_ep.items():
                    ep_num = int(ep_str)
                    ep_pref = (
                        select_studio_pref(
                            pref_pool,
                            anilist_id=aid,
                            series_id=res.series_id,
                            episode_number=ep_num,
                        )
                        if ep_prefs
                        else pref
                    )
                    if any(t["type"] in {"raw", "subEn", "subJa"} for t in trs):
                        raw_or_en_max = max(raw_or_en_max, ep_num)
                    for t in trs:
                        matches_pref = True
                        if ep_pref:
                            if (
                                ep_pref.get("translation_type")
                                and t["type"] != ep_pref["translation_type"]
                            ):
                                matches_pref = False
                            if (
                                ep_pref.get("quality_type")
                                and t["quality_type"] != ep_pref["quality_type"]
                            ):
                                matches_pref = False
                            if ep_pref.get("min_height") and int(t.get("height") or 0) < int(
                                ep_pref["min_height"]
                            ):
                                matches_pref = False
                            if ep_pref.get("author_pattern") and not author_matches_text(
                                t.get("authors"), t.get("authors_list"), ep_pref["author_pattern"]
                            ):
                                matches_pref = False
                        else:
                            # Default preferred signal: any ru sub/dub or subEn.
                            matches_pref = t["type"] in {"subRu", "voiceRu", "subEn"}

                        if matches_pref:
                            pref_max = max(pref_max, ep_num)
                            air_ts = media_sched.get(ep_num)
                            add_ts = _parse_iso_ts(t.get("added_at"))
                            if air_ts and add_ts and add_ts >= air_ts:
                                lag_hours.append((add_ts - air_ts) / 3600.0)

                unwatched_in_pref = max(0, pref_max - progress)
                median_lag = round(statistics.median(lag_hours), 1) if lag_hours else None
                item.update(
                    {
                        "stage_raw_or_en_episode": raw_or_en_max,
                        "stage_preferred_episode": pref_max,
                        "unwatched_ready_count": unwatched_in_pref,
                        "studio_pref": pref,
                        "median_studio_lag_hours": median_lag,
                        "has_bd": matrix.get("has_bd"),
                    }
                )
                # Compute ETA if JP aired ahead of preferred studio.
                if jp_aired_ep and pref_max < jp_aired_ep and median_lag is not None:
                    next_ep_air = media_sched.get(pref_max + 1)
                    if next_ep_air:
                        eta_h = round((next_ep_air + median_lag * 3600 - now) / 3600.0, 1)
                        item["estimated_next_drop_in_hours"] = eta_h

            ongoing_pipeline.append(item)

        # Scan recent Anime365 feed for hits matching ANY series on user's list.
        all_resolved = await self.resolver.resolve_many_anilist(
            [(int(e["mediaId"]), (e.get("media") or {}).get("idMal")) for e in all_entries]
        )
        series_to_entry: dict[int, dict[str, Any]] = {}
        for entry in all_entries:
            res = all_resolved.get(int(entry["mediaId"]))
            if res and res.series_id:
                series_to_entry[res.series_id] = entry

        recent_hits: list[dict[str, Any]] = []
        recent_trs = await self.a365.get_translations(
            feed="recent", is_active=1, limit=min(max(recent_feed_limit, 20), 200)
        )
        for tr in recent_trs:
            if not tr.series_id or tr.series_id not in series_to_entry:
                continue
            entry = series_to_entry[tr.series_id]
            media = entry.get("media") or {}
            ep_obj = tr.episode
            ep_int = parse_main_episode_int(ep_obj) if ep_obj else None
            progress = int(entry.get("progress") or 0)
            if ep_int is not None and ep_int <= progress and tr.quality_type != "bd":
                continue
            recent_hits.append(
                {
                    "translation_id": int(tr.id),
                    "series_id": int(tr.series_id),
                    "anilist_id": int(entry["mediaId"]),
                    "title": (media.get("title") or {}).get("romaji"),
                    "my_list_status": entry.get("status"),
                    "my_progress": progress,
                    "episode_int": ep_int,
                    "type": tr.type,
                    "quality_type": tr.quality_type,
                    "height": tr.height,
                    "authors": tr.authors_summary,
                    "added_date_time": tr.added_date_time,
                    "watch_url": tr.url,
                }
            )

        # Check Blu-ray availability on up to 20 top-priority FINISHED PLANNING/PAUSED titles.
        bd_ready: list[dict[str, Any]] = []
        if check_bd_upgrades:
            finished_pp = [
                e for e in planning_paused if (e.get("media") or {}).get("status") == "FINISHED"
            ]
            finished_pp.sort(
                key=lambda e: (
                    int(e.get("priority") or 0),
                    int((e.get("media") or {}).get("averageScore") or 0),
                ),
                reverse=True,
            )
            finished_pp = finished_pp[:20]
            pp_sids = [
                res.series_id
                for entry in finished_pp
                if (res := all_resolved.get(int(entry["mediaId"]))) and res.series_id
            ]
            pp_matrices = await self._prefetch_release_matrices(pp_sids)
            for entry in finished_pp:
                aid = int(entry["mediaId"])
                res = all_resolved.get(aid)
                if not res or not res.series_id:
                    continue
                matrix = pp_matrices.get(res.series_id)
                if not matrix:
                    continue
                if matrix.get("has_bd"):
                    media = entry.get("media") or {}
                    total_eps = media.get("episodes") or matrix.get("total_main_episodes") or 0
                    bd_ready.append(
                        {
                            "anilist_id": aid,
                            "series_id": res.series_id,
                            "title": (media.get("title") or {}).get("romaji"),
                            "list_status": entry.get("status"),
                            "bd_episodes": matrix.get("bd_episodes_count"),
                            "total_episodes": total_eps,
                            "full_bd": total_eps > 0
                            and int(matrix.get("bd_episodes_count") or 0) >= total_eps,
                        }
                    )

        ongoing_pipeline.sort(
            key=lambda x: (int(x.get("unwatched_ready_count") or 0), x.get("title") or ""),
            reverse=True,
        )
        return {
            "ongoing_pipeline": ongoing_pipeline,
            "recent_matching_drops": recent_hits[:40],
            "bd_ready_in_backlog": bd_ready,
        }

    async def audit_franchise(
        self,
        *,
        anilist_username: str | None = None,
        min_score: int = 70,
        relation_types: list[str] | None = None,
        check_availability: bool = True,
        limit: int = 30,
    ) -> dict[str, Any]:
        """Find released sequels/movies/OVAs of shows you liked that aren't in your list yet."""
        user_id, user_name = await self.anilist.resolve_user_identity(user_name=anilist_username)
        all_entries = await self.anilist.get_user_lists(user_id=user_id, user_name=user_name)
        known_al_ids = {int(e["mediaId"]) for e in all_entries}
        wanted_rels = {
            r.upper() for r in (relation_types or ["SEQUEL", "SIDE_STORY", "PREQUEL", "SPIN_OFF"])
        }

        missing: dict[int, dict[str, Any]] = {}
        for entry in all_entries:
            if entry.get("status") not in {"COMPLETED", "CURRENT", "REPEATING"}:
                continue
            my_score = int(round(float(entry.get("score") or 0)))
            if min_score > 0 and my_score > 0 and my_score < min_score:
                continue
            media = entry.get("media") or {}
            src_title = (media.get("title") or {}).get("romaji")
            edges = ((media.get("relations") or {}).get("edges")) or []
            for edge in edges:
                rel_type = str(edge.get("relationType") or "").upper()
                node = edge.get("node") or {}
                if node.get("type") != "ANIME":
                    continue
                if rel_type not in wanted_rels:
                    continue
                node_id = int(node["id"])
                if node_id in known_al_ids:
                    continue
                if node.get("status") not in {"FINISHED", "RELEASING"}:
                    continue
                if node_id not in missing:
                    missing[node_id] = {
                        "anilist_id": node_id,
                        "mal_id": node.get("idMal"),
                        "title": (node.get("title") or {}).get("romaji"),
                        "title_en": (node.get("title") or {}).get("english"),
                        "format": node.get("format"),
                        "status": node.get("status"),
                        "episodes": node.get("episodes"),
                        "season_year": node.get("seasonYear"),
                        "average_score": node.get("averageScore"),
                        "site_url": node.get("siteUrl"),
                        "relation_type": rel_type,
                        "from_watched_title": src_title,
                        "from_my_score": my_score,
                    }

        candidates = sorted(
            missing.values(),
            key=lambda x: (int(x.get("from_my_score") or 0), int(x.get("average_score") or 0)),
            reverse=True,
        )[:limit]

        if check_availability and candidates:
            res_map = await self.resolver.resolve_many_anilist(
                [(int(c["anilist_id"]), c.get("mal_id")) for c in candidates]
            )
            avail_sids = [
                res.series_id
                for c in candidates
                if (res := res_map.get(int(c["anilist_id"]))) and res.series_id
            ]
            avail_matrices = await self._prefetch_release_matrices(avail_sids)
            for c in candidates:
                res = res_map.get(int(c["anilist_id"]))
                if res and res.series_id:
                    c["series_id"] = res.series_id
                    matrix = avail_matrices.get(res.series_id)
                    if matrix:
                        c["anime365_available"] = matrix.get("total_main_episodes", 0) > 0
                        c["has_bd"] = matrix.get("has_bd")
                        c["coverage_by_type"] = matrix.get("coverage_by_type")
                    else:
                        c["anime365_available"] = None
                else:
                    c["series_id"] = None
                    c["anime365_available"] = False

        return {
            "total_missing_found": len(missing),
            "returned": len(candidates),
            "missing_installments": candidates,
        }

    async def _rank_episode_translations(
        self,
        *,
        series_id: int | None = None,
        episode_number: int | None = None,
        anilist_id: int | None = None,
        translation_id: int | None = None,
        translation_type: str | None = None,
        author_pattern: str | None = None,
        quality_type: str | None = None,
        min_height: int | None = None,
        use_studio_pref: bool = True,
    ) -> tuple[Any, list[Translation], list[Translation], dict[str, Any]]:
        """Resolve episode and return ranked matching translations (best first) + selection meta."""
        if translation_id is not None and series_id is None:
            chosen = await self.a365.get_translation_by_id(translation_id)
            ep_obj = chosen.episode
            ep_id = int(chosen.episode_id or (ep_obj.id if ep_obj is not None else 0))
            return (
                ep_obj,
                [],
                [chosen],
                {
                    "min_height": min_height,
                    "series_id": int(chosen.series_id or 0),
                    "episode_id": ep_id,
                    "episode_number": (
                        episode_number
                        if episode_number is not None
                        else (parse_main_episode_int(ep_obj) if ep_obj is not None else None)
                    ),
                },
            )

        if series_id is None or episode_number is None:
            raise ValueError("Provide series_id + episode_number or explicit translation_id.")

        series = await self.a365.get_series_by_id(series_id)
        ep = next(
            (e for e in (series.episodes or []) if parse_main_episode_int(e) == episode_number),
            None,
        )
        if ep is None:
            raise ValueError(f"Episode {episode_number} not found in series {series_id}.")

        translations = await self.a365.get_translations_for_episodes([int(ep.id)])

        if translation_id is not None:
            chosen = next((t for t in translations if int(t.id) == translation_id), None)
            if chosen is None:
                chosen = await self.a365.get_translation_by_id(translation_id)
            return ep, translations, [chosen], {"min_height": min_height}

        pref = (
            await self.store.resolve_studio_pref(
                anilist_id=anilist_id, series_id=series_id, episode_number=episode_number
            )
            if use_studio_pref
            else None
        )
        use_type, use_author, use_qual, use_height = _merge_studio_pref(
            pref,
            translation_type=translation_type,
            author_pattern=author_pattern,
            quality_type=quality_type,
            min_height=min_height,
        )

        filtered, dropped = _select_ranked_translations(
            translations,
            use_type=use_type,
            use_author=use_author,
            use_qual=use_qual,
            use_height=use_height,
            allow_fallback=use_studio_pref,
            explicit_type=translation_type is not None,
        )
        if not filtered:
            if translation_type is not None:
                raise ValueError(
                    f"No active translation matching type '{translation_type}' "
                    f"found for episode {episode_number}."
                )
            raise ValueError(f"No active translation found for episode {episode_number}.")

        meta: dict[str, Any] = {"min_height": use_height}
        if pref is not None:
            meta["pref_scope"] = pref["scope_key"]
        if dropped:
            meta["pref_fallback"] = {
                "dropped": dropped,
                "requested": {
                    k: v
                    for k, v in (
                        ("type", use_type),
                        ("author", use_author),
                        ("quality", use_qual),
                    )
                    if v is not None
                },
            }
            if pref is not None:
                meta["pref_fallback"]["scope_key"] = pref["scope_key"]
        return ep, translations, filtered, meta

    async def _fetch_embed_info(self, tid: int) -> tuple[dict[str, Any] | None, str | None]:
        try:
            embed = await self.a365.get_translation_embed(tid)
            # Keep exact order of multipart stream[].urls (sequential segments, not mirrors).
            return {
                "embed_url": embed.embed_url,
                "subtitles_url": embed.subtitles_url,
                "subtitles_vtt_url": embed.subtitles_vtt_url,
                "streams": [
                    {
                        "height": s.height,
                        "segment_count": len(s.urls),
                        "is_multipart": len(s.urls) > 1,
                        "urls": s.urls,
                    }
                    for s in (embed.stream or [])
                ],
            }, None
        except Exception as exc:
            return None, str(exc)

    async def resolve_stream_or_play(
        self,
        *,
        series_id: int | None = None,
        mal_id: int | None = None,
        episode_number: int | None = None,
        anilist_id: int | None = None,
        translation_id: int | None = None,
        translation_type: str | None = None,
        author_pattern: str | None = None,
        quality_type: str | None = None,
        min_height: int | None = None,
        secondary_sub_lang: Literal["subRu", "subEn", "subJa", "subUk"] | None = None,
        start_time: str | None = None,
        paused: bool = False,
        launch_player: Literal["none", "iina", "mpv", "browser"] = "none",
        include_streams: Literal["none", "summary", "best", "all"] = "none",
    ) -> dict[str, Any]:
        """Resolve watch URL, subtitles, AniSkip, optional stream, and safe local playback."""
        start_ms: int | None = None
        start_sec: float | None = None
        if start_time is not None:
            start_ms = parse_timestamp_to_ms(start_time)
            start_sec = max(0.0, start_ms / 1000.0)

        ep, translations, candidates, sel_meta = await self._rank_episode_translations(
            series_id=series_id,
            episode_number=episode_number,
            anilist_id=anilist_id,
            translation_id=translation_id,
            translation_type=translation_type,
            author_pattern=author_pattern,
            quality_type=quality_type,
            min_height=min_height,
            use_studio_pref=True,
        )
        chosen = candidates[0]
        tid = int(chosen.id)
        eff_series_id = (
            series_id
            if series_id is not None
            else int(sel_meta.get("series_id") or chosen.series_id or 0)
        )
        eff_ep_id = (
            int(ep.id)
            if ep is not None
            else int(sel_meta.get("episode_id") or chosen.episode_id or 0)
        )
        eff_ep_num = (
            episode_number if episode_number is not None else sel_meta.get("episode_number")
        )
        eff_mal_id = mal_id or (chosen.series.my_anime_list_id if chosen.series else None)
        eff_al_id = anilist_id or (chosen.series.anilist_id if chosen.series else None)
        if secondary_sub_lang and not translations and eff_ep_id:
            translations = await self.a365.get_translations_for_episodes([eff_ep_id])

        stream_info: dict[str, Any] | None = None
        stream_error: str | None = None
        fallback_from: dict[str, Any] | None = None
        effective_min_h = sel_meta.get("min_height")
        need_embed = (
            launch_player in {"iina", "mpv"}
            or include_streams != "none"
            or effective_min_h is not None
        )

        if self.a365.has_token and need_embed:
            stream_info, stream_error = await self._fetch_embed_info(tid)

            # Guard against misleading Anime365 metadata (e.g. BD listed as 1080p, embed only 360p).
            def _max_h(info: dict[str, Any] | None) -> int:
                streams = (info or {}).get("streams") or []
                return max((int(s["height"] or 0) for s in streams), default=0)

            desired_min_h = (
                effective_min_h
                if effective_min_h is not None
                else (720 if int(chosen.height or 0) >= 720 else None)
            )
            cur_max_h = _max_h(stream_info)
            if (
                translation_id is None
                and desired_min_h is not None
                and cur_max_h < desired_min_h
                and len(candidates) > 1
            ):
                best_cand = chosen
                best_info = stream_info
                best_err = stream_error
                best_h = cur_max_h
                for alt in candidates[1:5]:
                    if alt.type != chosen.type:
                        continue
                    alt_info, alt_err = await self._fetch_embed_info(int(alt.id))
                    alt_h = _max_h(alt_info)
                    if alt_h > best_h:
                        best_cand, best_info, best_err, best_h = alt, alt_info, alt_err, alt_h
                        if alt_h >= desired_min_h:
                            break
                if int(best_cand.id) != tid:
                    fallback_from = {
                        "translation_id": tid,
                        "quality_type": chosen.quality_type,
                        "authors": chosen.authors_summary,
                        "declared_height": chosen.height,
                        "actual_max_height": cur_max_h,
                    }
                    chosen = best_cand
                    tid = int(chosen.id)
                    stream_info = best_info
                    stream_error = best_err

        is_softsub = bool(chosen.type and chosen.type.startswith("sub"))

        # Download local .ass/.vtt subtitle(s) if requested for player launch.
        primary_sub_path: str | None = None
        secondary_sub_path: str | None = None
        subtitle_error: str | None = None
        if is_softsub and launch_player in {"iina", "mpv"}:
            try:
                doc, _ = await self.subtitles.ensure_indexed(
                    chosen,
                    anilist_id=eff_al_id,
                    episode_int=eff_ep_num,
                    require_raw_file=True,
                )
                raw_path = doc.get("raw_path")
                if raw_path and Path(str(raw_path)).is_file():
                    primary_sub_path = str(raw_path)
            except Exception as exc:
                primary_sub_path = None
                subtitle_error = str(exc)

        if secondary_sub_lang:
            sec_candidates = self.subtitles.rank_subtitle_translations(
                translations,
                lang_type=secondary_sub_lang,
                preferred_quality=chosen.quality_type,
            )
            sec_hit = await self.subtitles.ensure_first_available(
                sec_candidates,
                anilist_id=eff_al_id,
                episode_int=eff_ep_num,
                require_raw_file=launch_player in {"iina", "mpv"},
            )
            if sec_hit is not None:
                _, sec_doc, _ = sec_hit
                sec_raw = sec_doc.get("raw_path")
                if sec_raw and str(sec_raw) != primary_sub_path and Path(str(sec_raw)).is_file():
                    secondary_sub_path = str(sec_raw)

        aniskip = (
            await self.subtitles.get_aniskip_times(eff_mal_id, eff_ep_num)
            if (eff_mal_id and eff_ep_num is not None)
            else []
        )

        launched: dict[str, Any] = {"player": launch_player, "launched": False}
        if launch_player == "browser":
            if chosen.url:
                cmd = ["open", chosen.url] if sys.platform == "darwin" else ["xdg-open", chosen.url]
                subprocess.Popen(cmd)
                launched = {"player": "browser", "launched": True, "url": chosen.url}
            if start_ms is not None or paused:
                launched["note"] = (
                    "Browser URL launch does not seek/pause; control page <video> / "
                    "videojs.players['main-video'] if needed."
                )
        elif launch_player == "none":
            if start_ms is not None or paused:
                launched["note"] = "--at/--pause only apply when launching --player iina or mpv."
        elif launch_player in {"iina", "mpv"}:
            if not stream_info or not stream_info.get("streams"):
                launched["error"] = (
                    stream_error
                    or "Direct stream unavailable (requires Anime365 premium access_token)."
                )
            else:
                best_stream = max(stream_info["streams"], key=lambda s: int(s["height"] or 0))
                urls: list[str] = best_stream["urls"]
                if not urls:
                    launched["error"] = "No stream URLs returned."
                elif launch_player == "iina":
                    iina_cli = shutil.which("iina") or (
                        "/Applications/IINA.app/Contents/MacOS/iina-cli"
                        if shutil.which("/Applications/IINA.app/Contents/MacOS/iina-cli")
                        else None
                    )
                    if not iina_cli:
                        launched["error"] = "IINA CLI not found (`iina` or IINA.app)."
                    else:
                        cmd = _build_player_cmd(
                            "iina",
                            iina_cli,
                            urls,
                            primary_sub_path=primary_sub_path,
                            secondary_sub_path=secondary_sub_path,
                            start_sec=start_sec,
                            paused=paused,
                        )
                        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        launched = {
                            "player": "iina",
                            "launched": True,
                            "height": best_stream["height"],
                            "segments": len(urls),
                            "primary_sub": primary_sub_path,
                            "secondary_sub": secondary_sub_path,
                        }
                        if subtitle_error:
                            launched["subtitle_error"] = subtitle_error
                elif launch_player == "mpv":
                    mpv_bin = shutil.which("mpv")
                    if not mpv_bin:
                        launched["error"] = "mpv not found on PATH."
                    else:
                        cmd = _build_player_cmd(
                            "mpv",
                            mpv_bin,
                            urls,
                            primary_sub_path=primary_sub_path,
                            secondary_sub_path=secondary_sub_path,
                            start_sec=start_sec,
                            paused=paused,
                        )
                        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        launched = {
                            "player": "mpv",
                            "launched": True,
                            "height": best_stream["height"],
                            "segments": len(urls),
                            "primary_sub": primary_sub_path,
                            "secondary_sub": secondary_sub_path,
                        }
                        if subtitle_error:
                            launched["subtitle_error"] = subtitle_error

        if start_ms is not None:
            launched["start_time"] = format_ms(start_ms, subsecond="auto")
        if paused:
            launched["paused"] = True

        # Avoid dumping multi-KB signed CDN hex URLs into LLM context unless explicitly requested.
        returned_stream: dict[str, Any] | None = None
        if stream_info is not None:
            if include_streams == "all":
                returned_stream = stream_info
            elif include_streams == "best":
                streams = stream_info.get("streams") or []
                best_only = [max(streams, key=lambda s: int(s["height"] or 0))] if streams else []
                returned_stream = {
                    "embed_url": stream_info.get("embed_url"),
                    "streams": best_only,
                }
            else:
                returned_stream = {
                    "embed_url": stream_info.get("embed_url"),
                    "available_heights": sorted(
                        {
                            int(s["height"])
                            for s in (stream_info.get("streams") or [])
                            if s["height"]
                        },
                        reverse=True,
                    ),
                }

        if fallback_from:
            launched["fallback_from"] = fallback_from
        if sel_meta.get("pref_scope"):
            launched["pref_scope"] = sel_meta["pref_scope"]
        if sel_meta.get("pref_fallback"):
            launched["pref_fallback"] = sel_meta["pref_fallback"]

        return {
            "series_id": eff_series_id,
            "episode_id": eff_ep_id,
            "episode_number": eff_ep_num,
            "translation": {
                "translation_id": tid,
                "type": chosen.type,
                "quality_type": chosen.quality_type,
                "height": chosen.height,
                "duration_s": (
                    round(float(chosen.duration), 2) if chosen.duration is not None else None
                ),
                "authors": chosen.authors_summary,
                "watch_url": chosen.url,
                "public_ass_url": self.a365.public_subtitle_url(tid, "ass") if is_softsub else None,
                "public_vtt_url": self.a365.public_subtitle_url(tid, "vtt") if is_softsub else None,
            },
            "stream": returned_stream,
            "stream_error": stream_error,
            "aniskip": aniskip,
            "playback": launched,
        }

    async def get_stream_url(
        self,
        *,
        series_id: int | None = None,
        episode_number: int | None = None,
        anilist_id: int | None = None,
        translation_id: int | None = None,
        translation_type: str | None = "raw",
        author_pattern: str | None = None,
        quality_type: str | None = None,
        lowest: bool = False,
        allow_multipart: bool = False,
    ) -> dict[str, Any]:
        """Return direct stream URL(s) for piping into ffmpeg/mpv without polluting LLM context."""
        if not self.a365.has_token:
            raise RuntimeError("Anime365 premium access_token is required for direct stream URLs.")

        _, _, candidates, sel_meta = await self._rank_episode_translations(
            series_id=series_id,
            episode_number=episode_number,
            anilist_id=anilist_id,
            translation_id=translation_id,
            translation_type=translation_type if translation_id is None else None,
            author_pattern=author_pattern,
            quality_type=quality_type,
            use_studio_pref=False,
        )
        chosen = candidates[0]
        tid = int(chosen.id)
        eff_series_id = (
            series_id
            if series_id is not None
            else int(sel_meta.get("series_id") or chosen.series_id or 0)
        )
        eff_ep_num = (
            episode_number if episode_number is not None else sel_meta.get("episode_number")
        )
        embed = await self.a365.get_translation_embed(tid)
        all_streams = [s for s in (embed.stream or []) if s.urls]
        if not all_streams:
            raise RuntimeError(
                f"No stream available for translation {tid} (requires Anime365 premium)."
            )
        streams = all_streams if allow_multipart else [s for s in all_streams if len(s.urls) == 1]
        if not streams:
            raise ValueError(
                f"Translation {tid} only has multipart streams; pass --allow-multipart "
                "to output all segment URLs."
            )
        picked = (
            min(streams, key=lambda s: int(s.height or 9999))
            if lowest
            else max(streams, key=lambda s: int(s.height or 0))
        )
        return {
            "url": picked.urls[0],
            "urls": picked.urls,
            "height": picked.height,
            "multipart": len(picked.urls) > 1,
            "segment_count": len(picked.urls),
            "series_id": eff_series_id,
            "episode_number": eff_ep_num,
            "translation_id": tid,
            "type": chosen.type,
            "quality_type": chosen.quality_type,
            "authors": chosen.authors_summary,
        }

    async def extract_audio_clip(
        self,
        *,
        series_id: int | None = None,
        episode_number: int | None = None,
        start_time: str,
        duration_sec: float = 12.0,
        anilist_id: int | None = None,
        translation_id: int | None = None,
        translation_type: str | None = "raw",
        author_pattern: str | None = None,
        quality_type: str | None = None,
        output_path: str | None = None,
    ) -> dict[str, Any]:
        """Extract a short MP3 audio clip from an Anime365 stream via ffmpeg."""
        if not shutil.which("ffmpeg"):
            raise RuntimeError("ffmpeg is required on PATH to extract audio clips.")
        if not self.a365.has_token:
            raise RuntimeError("Anime365 premium access_token is required to extract audio clips.")

        start_ms = parse_timestamp_to_ms(start_time)
        start_s = max(0.0, start_ms / 1000.0)
        dur = max(1.0, min(60.0, float(duration_sec)))

        _, _, candidates, sel_meta = await self._rank_episode_translations(
            series_id=series_id,
            episode_number=episode_number,
            anilist_id=anilist_id,
            translation_id=translation_id,
            translation_type=translation_type if translation_id is None else None,
            author_pattern=author_pattern,
            quality_type=quality_type,
            use_studio_pref=False,
        )
        chosen = candidates[0]
        eff_series_id = (
            series_id
            if series_id is not None
            else int(sel_meta.get("series_id") or chosen.series_id or 0)
        )
        eff_ep_num = (
            episode_number if episode_number is not None else sel_meta.get("episode_number")
        )

        tid = int(chosen.id)
        embed = await self.a365.get_translation_embed(tid)
        single_streams = [s for s in (embed.stream or []) if len(s.urls) == 1]
        if not single_streams:
            raise RuntimeError(
                f"No single-segment stream available for translation {tid} "
                "(requires Anime365 premium and non-multipart stream)."
            )
        # Pick lowest video height for fastest audio-only extraction (-vn).
        picked_stream = min(single_streams, key=lambda s: int(s.height or 9999))
        stream_url = picked_stream.urls[0]

        if output_path:
            out_file = Path(output_path).expanduser().resolve()
            out_file.parent.mkdir(parents=True, exist_ok=True)
        else:
            clips_dir = self.settings.clips_dir
            clips_dir.mkdir(parents=True, exist_ok=True)
            ep_tag = eff_ep_num if eff_ep_num is not None else 0
            out_file = clips_dir / f"s{eff_series_id}_e{ep_tag}_t{tid}_{start_ms}ms.mp3"

        cmd = [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-ss",
            f"{start_s:.3f}",
            "-i",
            stream_url,
            "-t",
            f"{dur:.3f}",
            "-vn",
            "-acodec",
            "libmp3lame",
            "-q:a",
            "5",
            str(out_file),
        ]
        proc = await asyncio.to_thread(
            subprocess.run,
            cmd,
            capture_output=True,
            text=True,
            timeout=45,
        )
        if proc.returncode != 0 or not out_file.is_file():
            err = (proc.stderr or "").strip()[:300]
            raise RuntimeError(f"ffmpeg failed (rc={proc.returncode}): {err}")

        return {
            "path": str(out_file),
            "bytes": out_file.stat().st_size,
            "series_id": eff_series_id,
            "episode_number": eff_ep_num,
            "translation_id": tid,
            "type": chosen.type,
            "quality_type": chosen.quality_type,
            "authors": chosen.authors_summary,
            "start_time": format_ms(start_ms, subsecond="auto"),
            "duration_sec": dur,
        }

    async def extract_frames(
        self,
        *,
        series_id: int | None = None,
        episode_number: int | None = None,
        start_time: str = "00:00",
        duration_sec: float = 30.0,
        fps: float = 1.0,
        single: bool = False,
        tile_width: int = 320,
        max_frames: int = 36,
        lowest: bool | None = None,
        anilist_id: int | None = None,
        translation_id: int | None = None,
        translation_type: str | None = "raw",
        author_pattern: str | None = None,
        quality_type: str | None = None,
        output_path: str | None = None,
    ) -> dict[str, Any]:
        """Extract a compact tiled JPEG storyboard grid or single high-res still via ffmpeg."""
        if not shutil.which("ffmpeg"):
            raise RuntimeError("ffmpeg is required on PATH to extract video frames.")
        if not self.a365.has_token:
            raise RuntimeError("Anime365 premium access_token is required to extract video frames.")

        start_ms = parse_timestamp_to_ms(start_time)
        start_s = max(0.0, start_ms / 1000.0)
        is_single = single or duration_sec <= 0
        use_lowest = (not is_single) if lowest is None else lowest

        _, _, candidates, sel_meta = await self._rank_episode_translations(
            series_id=series_id,
            episode_number=episode_number,
            anilist_id=anilist_id,
            translation_id=translation_id,
            translation_type=translation_type if translation_id is None else None,
            author_pattern=author_pattern,
            quality_type=quality_type,
            use_studio_pref=False,
        )
        chosen = candidates[0]
        eff_series_id = (
            series_id
            if series_id is not None
            else int(sel_meta.get("series_id") or chosen.series_id or 0)
        )
        eff_ep_num = (
            episode_number if episode_number is not None else sel_meta.get("episode_number")
        )
        ep_tag = eff_ep_num if eff_ep_num is not None else 0
        tid = int(chosen.id)
        embed = await self.a365.get_translation_embed(tid)
        single_streams = [s for s in (embed.stream or []) if len(s.urls) == 1]
        if not single_streams:
            raise RuntimeError(
                f"No single-segment stream available for translation {tid} "
                "(requires Anime365 premium and non-multipart stream)."
            )
        picked = (
            min(single_streams, key=lambda s: int(s.height or 9999))
            if use_lowest
            else max(single_streams, key=lambda s: int(s.height or 0))
        )
        stream_url = picked.urls[0]

        if is_single:
            if output_path:
                out_file = Path(output_path).expanduser().resolve()
                out_file.parent.mkdir(parents=True, exist_ok=True)
            else:
                frames_dir = self.settings.frames_dir
                frames_dir.mkdir(parents=True, exist_ok=True)
                out_file = frames_dir / f"s{eff_series_id}_e{ep_tag}_t{tid}_{start_ms}ms.png"

            cmd = [
                "ffmpeg",
                "-y",
                "-loglevel",
                "error",
                "-ss",
                f"{start_s:.3f}",
                "-i",
                stream_url,
                "-frames:v",
                "1",
                str(out_file),
            ]
            proc = await asyncio.to_thread(
                subprocess.run, cmd, capture_output=True, text=True, timeout=45
            )
            if proc.returncode != 0 or not out_file.is_file():
                err = (proc.stderr or "").strip()[:300]
                raise RuntimeError(f"ffmpeg failed (rc={proc.returncode}): {err}")

            return {
                "mode": "single",
                "path": str(out_file),
                "bytes": out_file.stat().st_size,
                "series_id": eff_series_id,
                "episode_number": eff_ep_num,
                "translation_id": tid,
                "height": picked.height,
                "type": chosen.type,
                "quality_type": chosen.quality_type,
                "authors": chosen.authors_summary,
                "start_time": format_ms(start_ms, subsecond="auto"),
            }

        dur = max(1.0, min(180.0, float(duration_sec)))
        cap_frames = max(1, min(36, int(max_frames)))
        eff_fps = max(0.1, min(4.0, float(fps)))
        est_frames = max(1, int(math.ceil(dur * eff_fps)))
        if est_frames > cap_frames:
            eff_fps = cap_frames / dur
            est_frames = cap_frames

        cols = min(6, max(1, math.ceil(math.sqrt(est_frames))))
        rows = math.ceil(est_frames / cols)
        width = max(160, min(640, int(tile_width)))

        if output_path:
            out_file = Path(output_path).expanduser().resolve()
            out_file.parent.mkdir(parents=True, exist_ok=True)
        else:
            frames_dir = self.settings.frames_dir
            frames_dir.mkdir(parents=True, exist_ok=True)
            out_file = frames_dir / f"s{eff_series_id}_e{ep_tag}_t{tid}_{start_ms}ms_grid.jpg"

        # round=up aligns tile i with source timestamp start + i/eff_fps (default round=near
        # shifts every tile forward by half a sampling period).
        vf = f"fps={eff_fps:.6g}:round=up,scale={width}:-2,tile={cols}x{rows}:padding=2:margin=2"
        cmd = [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-ss",
            f"{start_s:.3f}",
            "-i",
            stream_url,
            "-t",
            f"{dur:.3f}",
            "-vf",
            vf,
            "-frames:v",
            "1",
            "-q:v",
            "3",
            str(out_file),
        ]
        proc = await asyncio.to_thread(
            subprocess.run, cmd, capture_output=True, text=True, timeout=60
        )
        if proc.returncode != 0 or not out_file.is_file():
            err = (proc.stderr or "").strip()[:300]
            raise RuntimeError(f"ffmpeg failed (rc={proc.returncode}): {err}")

        step_ms = 1000.0 / eff_fps
        has_fractional_step = abs(step_ms - round(step_ms / 1000.0) * 1000.0) > 1e-3
        use_subsec = (start_ms % 1000 != 0) or has_fractional_step
        timestamps = [
            format_ms(round(start_ms + i * step_ms), subsecond=use_subsec)
            for i in range(est_frames)
        ]
        return {
            "mode": "grid",
            "path": str(out_file),
            "bytes": out_file.stat().st_size,
            "series_id": eff_series_id,
            "episode_number": eff_ep_num,
            "translation_id": tid,
            "height": picked.height,
            "type": chosen.type,
            "quality_type": chosen.quality_type,
            "authors": chosen.authors_summary,
            "start_time": format_ms(start_ms, subsecond="auto"),
            "duration_sec": dur,
            "fps": round(eff_fps, 3),
            "grid": {"cols": cols, "rows": rows, "tile_width": width, "frames": est_frames},
            "timestamps": timestamps,
        }
