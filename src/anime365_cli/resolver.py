# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""3-tier cross-platform ID resolver (SQLite mirror + Fribb/anime-lists + split overrides)."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

import httpx
from rapidfuzz import fuzz

from anime365_cli.anilist_client import AniListClient
from anime365_cli.anime365_client import Anime365Client
from anime365_cli.db import Store

FRIBB_URL = "https://raw.githubusercontent.com/Fribb/anime-lists/master/anime-list-full.json"
FRIBB_TTL_SECONDS = 7 * 86400

# Verified split-entry rules where Anime365/MAL merges two AniList entries into one series.
BUILTIN_SPLIT_OVERRIDES: dict[int, dict[str, Any]] = {
    # Attack on Titan: Final Season The Final Chapters (MAL 51535 = A365 26139, 2 eps)
    146984: {
        "series_id": 26139,
        "episode_offset": 0,
        "max_episodes": 1,
        "note": "AoT Final Chapters Part 1 (ep 1 of A365 26139)",
    },
    162314: {
        "series_id": 26139,
        "episode_offset": 1,
        "max_episodes": 1,
        "note": "AoT Final Chapters Part 2 (ep 2 of A365 26139, idMal=null on AniList)",
    },
}


@dataclass(slots=True)
class ResolvedIds:
    anilist_id: int | None = None
    series_id: int | None = None
    mal_id: int | None = None
    anidb_id: int | None = None
    tvdb_id: int | None = None
    tmdb_id: int | None = None
    episode_offset: int = 0
    max_episodes: int | None = None
    title: str | None = None
    source: str = "unresolved"

    def to_dict(self) -> dict[str, Any]:
        return {
            "anilist_id": self.anilist_id,
            "series_id": self.series_id,
            "mal_id": self.mal_id,
            "anidb_id": self.anidb_id,
            "tvdb_id": self.tvdb_id,
            "tmdb_id": self.tmdb_id,
            "episode_offset": self.episode_offset,
            "max_episodes": self.max_episodes,
            "title": self.title,
            "source": self.source,
        }


class IdResolver:
    """Resolve AniList <-> Anime365 <-> MAL <-> TVDB/TMDB IDs with minimal API calls."""

    def __init__(
        self,
        store: Store,
        a365: Anime365Client,
        anilist: AniListClient,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.store = store
        self.a365 = a365
        self.anilist = anilist
        self._http = http_client

    async def sync_catalog_index(
        self, *, force_full: bool = False, max_pages: int = 100
    ) -> dict[str, Any]:
        """Incrementally mirror Anime365 series IDs (~30 requests once, 1 request thereafter)."""
        after_id = 0 if force_full else await self.store.get_max_series_id()
        pages_fetched = 0
        rows_upserted = 0
        while pages_fetched < max_pages:
            rows = await self.a365.fetch_catalog_page(after_id=after_id, limit=1000)
            pages_fetched += 1
            if not rows:
                break
            rows_upserted += await self.store.upsert_series_batch(rows)
            new_max = max(r["series_id"] for r in rows)
            if new_max <= after_id or len(rows) < 1000:
                after_id = new_max
                break
            after_id = new_max

        now = str(int(time.time()))
        await self.store.set_meta("catalog_last_after_id", str(after_id))
        await self.store.set_meta("catalog_synced_at", now)
        stats = await self.store.get_stats()
        return {
            "pages_fetched": pages_fetched,
            "rows_upserted": rows_upserted,
            "max_series_id": after_id,
            "total_indexed": stats["counts"]["series_index"],
        }

    async def refresh_fribb_map(self, *, force: bool = False) -> dict[str, Any]:
        """Download and cache Fribb/anime-lists canonical ID mappings (weekly TTL)."""
        synced_raw = await self.store.get_meta("fribb_synced_at")
        if not force and synced_raw and int(time.time()) - int(synced_raw) < FRIBB_TTL_SECONDS:
            stats = await self.store.get_stats()
            if stats["counts"]["fribb_map"] > 0:
                return {"skipped": True, "total_rows": stats["counts"]["fribb_map"]}

        client = self._http or httpx.AsyncClient(timeout=30.0)
        owns = self._http is None
        try:
            resp = await client.get(FRIBB_URL, follow_redirects=True)
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, list):
                raise RuntimeError("Unexpected Fribb/anime-lists JSON payload.")
            inserted = await self.store.replace_fribb_map(data)
            return {"skipped": False, "total_rows": inserted}
        finally:
            if owns:
                await client.aclose()

    async def _enrich_fribb(self, resolved: ResolvedIds) -> ResolvedIds:
        row = None
        if resolved.anilist_id:
            row = await self.store.lookup_fribb_by_anilist(resolved.anilist_id)
        if not row and resolved.mal_id:
            row = await self.store.lookup_fribb_by_mal(resolved.mal_id)
        if row:
            resolved.anilist_id = resolved.anilist_id or row.get("anilist_id")
            resolved.mal_id = resolved.mal_id or row.get("mal_id")
            resolved.anidb_id = resolved.anidb_id or row.get("anidb_id")
            resolved.tvdb_id = resolved.tvdb_id or row.get("tvdb_id")
            resolved.tmdb_id = resolved.tmdb_id or row.get("tmdb_id")
        return resolved

    async def resolve(
        self,
        *,
        anilist_id: int | None = None,
        series_id: int | None = None,
        mal_id: int | None = None,
        query: str | None = None,
    ) -> ResolvedIds:
        """Resolve any combination of AniList ID, Anime365 series ID, MAL ID, or title query."""
        # 0. Check explicit user or built-in split overrides first.
        if anilist_id is not None:
            override = await self.store.get_override_by_anilist(
                anilist_id
            ) or BUILTIN_SPLIT_OVERRIDES.get(anilist_id)
            if override:
                override_sid = int(override["series_id"])
                res = ResolvedIds(
                    anilist_id=anilist_id,
                    series_id=override_sid,
                    mal_id=mal_id,
                    episode_offset=int(override.get("episode_offset") or 0),
                    max_episodes=override.get("max_episodes"),
                    source="override",
                )
                idx_row = await self.store.lookup_series_by_id(override_sid)
                if idx_row:
                    res.mal_id = res.mal_id or idx_row.get("mal_id")
                    res.anidb_id = idx_row.get("anidb_id")
                    res.title = idx_row.get("title_romaji") or idx_row.get("title_en")
                return await self._enrich_fribb(res)

        # 1. Resolve starting from Anime365 series_id.
        if series_id is not None:
            row = await self.store.lookup_series_by_id(series_id)
            if not row:
                try:
                    series = await self.a365.get_series_by_id(series_id)
                    row = self._series_obj_to_row(series)
                    await self.store.upsert_series_batch([row])
                except Exception:
                    row = None
            if row:
                res = ResolvedIds(
                    anilist_id=anilist_id or row.get("anilist_id"),
                    series_id=series_id,
                    mal_id=mal_id or row.get("mal_id"),
                    anidb_id=row.get("anidb_id"),
                    title=row.get("title_romaji") or row.get("title_en") or row.get("title_ru"),
                    source="series_index",
                )
                res = await self._enrich_fribb(res)
                if not res.anilist_id and res.mal_id:
                    media = await self.anilist.get_media_details(mal_id=res.mal_id)
                    if media:
                        res.anilist_id = int(media["id"])
                if res.anilist_id and not row.get("anilist_id"):
                    await self.store.update_series_anilist_ids([(series_id, res.anilist_id)])
                return res
            return ResolvedIds(anilist_id=anilist_id, series_id=series_id, mal_id=mal_id)

        # 2. Resolve starting from anilist_id.
        if anilist_id is not None:
            hits = await self.store.lookup_series_by_anilist(anilist_id)
            if hits:
                row = hits[0]
                return await self._enrich_fribb(
                    ResolvedIds(
                        anilist_id=anilist_id,
                        series_id=int(row["series_id"]),
                        mal_id=mal_id or row.get("mal_id"),
                        anidb_id=row.get("anidb_id"),
                        title=row.get("title_romaji") or row.get("title_en"),
                        source="series_index:anilist",
                    )
                )

            fribb = await self.store.lookup_fribb_by_anilist(anilist_id)
            eff_mal = mal_id or (fribb.get("mal_id") if fribb else None)
            if not eff_mal:
                media = await self.anilist.get_media_details(media_id=anilist_id)
                if media:
                    eff_mal = media.get("idMal")
                    title = (media.get("title") or {}).get("romaji")
                else:
                    title = None
            else:
                title = None

            if eff_mal:
                mal_hits = await self.store.lookup_series_by_mal(int(eff_mal))
                if mal_hits:
                    row = mal_hits[0]
                    return await self._enrich_fribb(
                        ResolvedIds(
                            anilist_id=anilist_id,
                            series_id=int(row["series_id"]),
                            mal_id=int(eff_mal),
                            anidb_id=row.get("anidb_id"),
                            title=row.get("title_romaji") or title,
                            source="series_index:mal",
                        )
                    )
                remote = await self.a365.get_series_by_mal_ids([int(eff_mal)])
                if remote:
                    rows = [self._series_obj_to_row(s) for s in remote]
                    await self.store.upsert_series_batch(rows)
                    chosen = self._pick_best_series(rows, anilist_id=anilist_id)
                    return await self._enrich_fribb(
                        ResolvedIds(
                            anilist_id=anilist_id,
                            series_id=int(chosen["series_id"]),
                            mal_id=int(eff_mal),
                            anidb_id=chosen.get("anidb_id"),
                            title=chosen.get("title_romaji") or title,
                            source="anime365:mal_api",
                        )
                    )

            return await self._enrich_fribb(
                ResolvedIds(
                    anilist_id=anilist_id, mal_id=eff_mal, title=title, source="anilist_only"
                )
            )

        # 3. Resolve starting from mal_id.
        if mal_id is not None:
            mal_hits = await self.store.lookup_series_by_mal(mal_id)
            if not mal_hits:
                remote = await self.a365.get_series_by_mal_ids([mal_id])
                if remote:
                    rows = [self._series_obj_to_row(s) for s in remote]
                    await self.store.upsert_series_batch(rows)
                    mal_hits = rows
            row = mal_hits[0] if mal_hits else None
            res = ResolvedIds(
                anilist_id=row.get("anilist_id") if row else None,
                series_id=int(row["series_id"]) if row else None,
                mal_id=mal_id,
                anidb_id=row.get("anidb_id") if row else None,
                title=row.get("title_romaji") if row else None,
                source="mal_lookup" if row else "unresolved",
            )
            res = await self._enrich_fribb(res)
            if not res.anilist_id:
                media = await self.anilist.get_media_details(mal_id=mal_id)
                if media:
                    res.anilist_id = int(media["id"])
                    res.title = res.title or (media.get("title") or {}).get("romaji")
            return res

        # 4. Resolve starting from free-text query.
        if query:
            a365_hits = await self.a365.search_series(query=query, limit=5)
            if a365_hits:
                rows = [self._series_obj_to_row(s) for s in a365_hits]
                await self.store.upsert_series_batch(rows)
                best, best_score = self._best_title_match_with_score(query, rows)
                if best and best_score >= 70.0:
                    return await self.resolve(
                        anilist_id=best.get("anilist_id"),
                        series_id=int(best["series_id"]),
                        mal_id=best.get("mal_id"),
                    )
            al_hits = (await self.anilist.search_media(search=query, per_page=5)).get("media") or []
            if al_hits:
                top = al_hits[0]
                return await self.resolve(
                    anilist_id=int(top["id"]),
                    mal_id=top.get("idMal"),
                )
            if a365_hits:
                rows = [self._series_obj_to_row(s) for s in a365_hits]
                best, _ = self._best_title_match_with_score(query, rows)
                if best:
                    return await self.resolve(
                        anilist_id=best.get("anilist_id"),
                        series_id=int(best["series_id"]),
                        mal_id=best.get("mal_id"),
                    )

        return ResolvedIds()

    async def resolve_many_series(self, series_ids: list[int]) -> dict[int, ResolvedIds]:
        """Bulk-resolve Anime365 series_ids -> AniList IDs via SQLite, Fribb & batched AniList."""
        unique = sorted(set(series_ids))
        if not unique:
            return {}

        idx_map = await self.store.lookup_series_bulk_by_id(unique)

        # Fetch any series missing from local series_index with bounded concurrency.
        missing_sids = [sid for sid in unique if sid not in idx_map]
        if missing_sids:
            sem = asyncio.Semaphore(4)

            async def _fetch_one(sid: int) -> dict[str, Any] | None:
                async with sem:
                    try:
                        s = await self.a365.get_series_by_id(sid)
                        return self._series_obj_to_row(s)
                    except Exception:
                        return None

            fetched = [r for r in await asyncio.gather(*(_fetch_one(s) for s in missing_sids)) if r]
            if fetched:
                await self.store.upsert_series_batch(fetched)
                for row in fetched:
                    idx_map[int(row["series_id"])] = row

        resolved: dict[int, ResolvedIds] = {}
        need_mal_lookup: list[tuple[int, int]] = []
        for sid in unique:
            row = idx_map.get(sid)
            if not row:
                resolved[sid] = ResolvedIds(series_id=sid, source="unmapped")
                continue
            al_id = row.get("anilist_id")
            mal_id = row.get("mal_id")
            res = ResolvedIds(
                anilist_id=int(al_id) if al_id else None,
                series_id=sid,
                mal_id=int(mal_id) if mal_id else None,
                anidb_id=row.get("anidb_id"),
                title=row.get("title_romaji") or row.get("title_en") or row.get("title_ru"),
                source="series_index" if al_id else "series_index:no_anilist",
            )
            resolved[sid] = res
            if res.anilist_id is None and res.mal_id is not None:
                need_mal_lookup.append((sid, res.mal_id))

        backfill: list[tuple[int, int]] = []
        if need_mal_lookup:
            # First check local Fribb cross-DB map (0 network calls).
            fribb_by_mal = await self.store.lookup_fribb_bulk_by_mal(
                [mid for _, mid in need_mal_lookup]
            )
            still_need_anilist: list[tuple[int, int]] = []
            for sid, mid in need_mal_lookup:
                f_row = fribb_by_mal.get(mid)
                if f_row and f_row.get("anilist_id"):
                    aid = int(f_row["anilist_id"])
                    resolved[sid].anilist_id = aid
                    resolved[sid].tvdb_id = f_row.get("tvdb_id")
                    resolved[sid].tmdb_id = f_row.get("tmdb_id")
                    resolved[sid].source = "fribb:mal"
                    backfill.append((sid, aid))
                else:
                    still_need_anilist.append((sid, mid))

            # Batch any remaining MAL IDs through AniList (50 IDs per GraphQL request).
            if still_need_anilist:
                media_list = await self.anilist.get_media_batch(
                    mal_ids=[mid for _, mid in still_need_anilist]
                )
                al_by_mal = {
                    int(m["idMal"]): int(m["id"])
                    for m in media_list
                    if m.get("idMal") and m.get("id")
                }
                for sid, mid in still_need_anilist:
                    aid = al_by_mal.get(mid)
                    if aid is not None:
                        resolved[sid].anilist_id = aid
                        resolved[sid].source = "anilist:mal_batch"
                        backfill.append((sid, aid))

        if backfill:
            await self.store.update_series_anilist_ids(backfill)

        return resolved

    async def resolve_many_anilist(
        self, entries: list[tuple[int, int | None]]
    ) -> dict[int, ResolvedIds]:
        """Bulk-resolve (anilist_id, mal_id) pairs with minimal Anime365 API traffic."""
        resolved: dict[int, ResolvedIds] = {}
        remaining: list[tuple[int, int | None]] = []

        # Tier 0: overrides
        user_overrides = {int(r["anilist_id"]): r for r in await self.store.list_overrides()}
        for aid, mid in entries:
            ov = user_overrides.get(aid) or BUILTIN_SPLIT_OVERRIDES.get(aid)
            if ov:
                resolved[aid] = ResolvedIds(
                    anilist_id=aid,
                    series_id=int(ov["series_id"]),
                    mal_id=mid,
                    episode_offset=int(ov.get("episode_offset") or 0),
                    max_episodes=ov.get("max_episodes"),
                    source="override",
                )
            else:
                remaining.append((aid, mid))

        # Tier 1: local series_index by anilist_id then mal_id
        if remaining:
            al_map = await self.store.lookup_series_bulk_by_anilist([a for a, _ in remaining])
            still_missing: list[tuple[int, int | None]] = []
            for aid, mid in remaining:
                row = al_map.get(aid)
                if row:
                    resolved[aid] = ResolvedIds(
                        anilist_id=aid,
                        series_id=int(row["series_id"]),
                        mal_id=mid or row.get("mal_id"),
                        anidb_id=row.get("anidb_id"),
                        title=row.get("title_romaji"),
                        source="series_index:anilist",
                    )
                else:
                    still_missing.append((aid, mid))

            mal_ids = [m for _, m in still_missing if m is not None]
            mal_map = await self.store.lookup_series_bulk_by_mal(mal_ids)
            need_remote_mal: list[tuple[int, int]] = []
            for aid, mid in still_missing:
                if mid is not None and mid in mal_map:
                    row = mal_map[mid]
                    resolved[aid] = ResolvedIds(
                        anilist_id=aid,
                        series_id=int(row["series_id"]),
                        mal_id=mid,
                        anidb_id=row.get("anidb_id"),
                        title=row.get("title_romaji"),
                        source="series_index:mal",
                    )
                elif mid is not None:
                    need_remote_mal.append((aid, mid))
                else:
                    # Try Fribb fallback for idMal=null entries
                    fribb = await self.store.lookup_fribb_by_anilist(aid)
                    if fribb and fribb.get("mal_id"):
                        need_remote_mal.append((aid, int(fribb["mal_id"])))
                    else:
                        resolved[aid] = ResolvedIds(anilist_id=aid, source="unmapped")

            # Tier 2: bulk remote myAnimeListId[] query (50 IDs per request)
            if need_remote_mal:
                remote = await self.a365.get_series_by_mal_ids([m for _, m in need_remote_mal])
                rows = [self._series_obj_to_row(s) for s in remote]
                if rows:
                    await self.store.upsert_series_batch(rows)
                by_mal: dict[int, list[dict[str, Any]]] = {}
                for row in rows:
                    if row.get("mal_id"):
                        by_mal.setdefault(int(row["mal_id"]), []).append(row)
                for aid, mid in need_remote_mal:
                    candidates = by_mal.get(mid) or []
                    if candidates:
                        chosen = self._pick_best_series(candidates, anilist_id=aid)
                        resolved[aid] = ResolvedIds(
                            anilist_id=aid,
                            series_id=int(chosen["series_id"]),
                            mal_id=mid,
                            anidb_id=chosen.get("anidb_id"),
                            title=chosen.get("title_romaji"),
                            source="anime365:mal_api",
                        )
                    else:
                        resolved[aid] = ResolvedIds(anilist_id=aid, mal_id=mid, source="unmapped")

        return resolved

    @staticmethod
    def _series_obj_to_row(series: Any) -> dict[str, Any]:
        titles = getattr(series, "titles", None)
        return {
            "series_id": int(series.id),
            "anilist_id": getattr(series, "anilist_id", None),
            "mal_id": getattr(series, "my_anime_list_id", None),
            "anidb_id": getattr(series, "ani_db_id", None),
            "title_romaji": getattr(titles, "romaji", None) if titles else None,
            "title_ru": getattr(titles, "ru", None) if titles else None,
            "title_en": getattr(titles, "en", None) if titles else None,
            "series_type": getattr(series, "type", None),
            "episodes_count": getattr(series, "number_of_episodes", None),
            "is_airing": getattr(series, "is_airing", None),
            "is_active": getattr(series, "is_active", None),
            "year": getattr(series, "year", None),
            "season": getattr(series, "season", None),
            "url": getattr(series, "url", None),
        }

    @staticmethod
    def _pick_best_series(
        candidates: list[dict[str, Any]], *, anilist_id: int | None
    ) -> dict[str, Any]:
        if anilist_id is not None:
            for item in candidates:
                if item.get("anilist_id") == anilist_id:
                    return item
        active = [c for c in candidates if c.get("is_active") != 0]
        return active[0] if active else candidates[0]

    @staticmethod
    def _best_title_match_with_score(
        query: str, rows: list[dict[str, Any]]
    ) -> tuple[dict[str, Any] | None, float]:
        if not rows:
            return None, 0.0
        q = query.lower().strip()
        best_row = rows[0]
        best_score = -1.0
        for row in rows:
            candidates = [
                t.lower()
                for t in (row.get("title_romaji"), row.get("title_en"), row.get("title_ru"))
                if t
            ]
            score = max((fuzz.WRatio(q, cand) for cand in candidates), default=0.0)
            if score > best_score:
                best_score = score
                best_row = row
        return best_row, max(best_score, 0.0)

    @staticmethod
    def _best_title_match(query: str, rows: list[dict[str, Any]]) -> dict[str, Any] | None:
        best, _ = IdResolver._best_title_match_with_score(query, rows)
        return best
