# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""Tests for 3-way merge sync engine, split-entry resolver, and episode filtering."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from anime365_cli.anime365_client import (
    AnimeListEntry,
    AnimeListSeries,
    Episode,
    PersonalListReadStatus,
    parse_main_episode_int,
)
from anime365_cli.db import Store
from anime365_cli.resolver import IdResolver
from anime365_cli.sync_engine import SyncEngine, plan_anilist_progress_steps


class FakeAniList:
    def __init__(self, entries: list[dict[str, Any]]) -> None:
        self.entries = {int(e["mediaId"]): dict(e) for e in entries}
        self.has_token = True
        self.saved_calls: list[dict[str, Any]] = []
        self.deleted_ids: list[int] = []
        self.batch_calls: list[dict[str, Any]] = []
        self.mal_to_al: dict[int, int] = {}

    async def get_user_lists(self, **_: Any) -> list[dict[str, Any]]:
        return list(self.entries.values())

    async def get_list_entry_for_media(self, media_id: int) -> dict[str, Any] | None:
        return self.entries.get(media_id)

    async def save_list_entry(self, media_id: int, **kwargs: Any) -> dict[str, Any]:
        self.saved_calls.append({"media_id": media_id, **kwargs})
        existing = self.entries.get(
            media_id,
            {
                "id": media_id + 1000,
                "mediaId": media_id,
                "status": "PLANNING",
                "progress": 0,
                "score": 0,
                "updatedAt": 100,
            },
        )
        if kwargs.get("status") is not None:
            existing["status"] = kwargs["status"]
        if kwargs.get("progress") is not None:
            existing["progress"] = kwargs["progress"]
        if kwargs.get("score_raw") is not None:
            existing["score"] = kwargs["score_raw"]
        existing["updatedAt"] = int(existing.get("updatedAt") or 100) + 1
        self.entries[media_id] = existing
        return existing

    async def delete_list_entry(self, entry_id: int) -> bool:
        self.deleted_ids.append(entry_id)
        return True

    async def get_media_details(self, **_: Any) -> dict[str, Any] | None:
        return None

    async def get_media_batch(
        self, *, media_ids: list[int] | None = None, mal_ids: list[int] | None = None
    ) -> list[dict[str, Any]]:
        self.batch_calls = getattr(self, "batch_calls", [])
        self.batch_calls.append({"media_ids": media_ids, "mal_ids": mal_ids})
        mapping = getattr(self, "mal_to_al", {})
        return [{"id": mapping[m], "idMal": m} for m in (mal_ids or []) if m in mapping]


class FakeAnime365:
    def __init__(self, entries: list[AnimeListEntry]) -> None:
        self.entries = {e.series_id: e for e in entries}
        self.has_token = True
        self.upsert_calls: list[dict[str, Any]] = []
        self.deleted_series: list[int] = []

    async def get_all_my_anime_list(self, **_: Any) -> list[AnimeListEntry]:
        return list(self.entries.values())

    async def upsert_my_anime_list_entry(
        self,
        series_id: int,
        *,
        status: Any = None,
        episodes: int | None = None,
        score: int | None = None,
        comment: str | None = None,
    ) -> AnimeListEntry:
        self.upsert_calls.append(
            {
                "series_id": series_id,
                "status": status,
                "episodes": episodes,
                "score": score,
                "comment": comment,
            }
        )
        cur = self.entries.get(series_id)
        entry = AnimeListEntry(
            id=cur.id if cur else series_id + 500,
            seriesId=series_id,
            status=status or (cur.status if cur else "planned"),
            episodes=episodes if episodes is not None else (cur.episodes if cur else 0),
            score=score if score is not None else (cur.score if cur else 0),
            comment=comment if comment is not None else (cur.comment if cur else None),
            updatedDateTime="2026-12-25T12:00:00Z",
            series=cur.series
            if cur
            else AnimeListSeries(id=series_id, title=f"Series {series_id}", posterUrl=""),
        )
        self.entries[series_id] = entry
        return entry

    async def delete_from_my_anime_list(self, series_id: int) -> bool:
        self.deleted_series.append(series_id)
        self.entries.pop(series_id, None)
        return True

    async def get_series_by_mal_ids(self, mal_ids: list[int]) -> list[Any]:
        return []


def _make_al(
    media_id: int, mal_id: int | None, status: str, progress: int, score: int, title: str
) -> dict[str, Any]:
    return {
        "id": media_id + 1000,
        "mediaId": media_id,
        "status": status,
        "progress": progress,
        "score": score,
        "updatedAt": 1700000000,
        "media": {"id": media_id, "idMal": mal_id, "title": {"romaji": title}},
    }


def _make_a365(
    series_id: int, status: PersonalListReadStatus, episodes: int, score: int, title: str
) -> AnimeListEntry:
    return AnimeListEntry(
        id=series_id + 100,
        seriesId=series_id,
        status=status,
        episodes=episodes,
        score=score,
        updatedDateTime="2026-12-25T11:00:00Z",
        series=AnimeListSeries(id=series_id, title=title, posterUrl=""),
    )


def _ep(ep_id: int, ep_int: str, ep_type: str = "tv", is_active: int = 1) -> Episode:
    return Episode(
        id=ep_id,
        seriesId=1,
        episodeFull=f"Episode {ep_int}",
        episodeInt=ep_int,
        episodeTitle="",
        episodeType=ep_type,
        firstUploadedDateTime="2026-01-01 00:00:00",
        isActive=is_active,
        isFirstUploaded=1,
    )


def test_parse_main_episode_int_filters_non_progress_episodes() -> None:
    assert parse_main_episode_int(_ep(1, "1", "tv", 1)) == 1
    assert parse_main_episode_int(_ep(2, "12.5", "tv", 1)) is None
    assert parse_main_episode_int(_ep(3, "-6", "preview", 1)) is None
    assert parse_main_episode_int(_ep(4, "1", "opening", 1)) is None
    assert parse_main_episode_int(_ep(5, "2", "tv", 0)) is None


@pytest.mark.asyncio
async def test_sync_3way_merge_preserves_repeating_decimal_scores_and_splits(
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / "sync.db")
    await store.open()
    try:
        await store.upsert_series_batch(
            [
                {
                    "series_id": 10,
                    "anilist_id": 100,
                    "mal_id": 1000,
                    "title_romaji": "Show A",
                    "is_active": 1,
                },
                {
                    "series_id": 20,
                    "anilist_id": 200,
                    "mal_id": 2000,
                    "title_romaji": "Show B",
                    "is_active": 1,
                },
                {
                    "series_id": 30,
                    "anilist_id": 300,
                    "mal_id": 3000,
                    "title_romaji": "Show C",
                    "is_active": 1,
                },
                {
                    "series_id": 40,
                    "anilist_id": 400,
                    "mal_id": 4000,
                    "title_romaji": "Show D",
                    "is_active": 1,
                },
                {
                    "series_id": 26139,
                    "anilist_id": 146984,
                    "mal_id": 51535,
                    "title_romaji": "AoT Final",
                    "is_active": 1,
                },
            ]
        )

        # Baseline for Show B (AniList REPEATING + decimal score 85; Anime365 advanced ep 4 -> 5!)
        await store.upsert_sync_baseline(
            anilist_id=200,
            series_id=20,
            base_al_status="REPEATING",
            base_al_progress=4,
            base_al_score_raw=85,
            base_al_updated_at=1700000000,
            base_a365_status="watching",
            base_a365_episodes=4,
            base_a365_score=8,
            base_a365_updated_at="2026-12-24T10:00:00Z",
        )

        # Baseline for Show D (deleted remotely on A365 -> must NOT auto-delete AniList!)
        await store.upsert_sync_baseline(
            anilist_id=400,
            series_id=40,
            base_al_status="CURRENT",
            base_al_progress=3,
            base_al_score_raw=0,
            base_al_updated_at=1700000000,
            base_a365_status="watching",
            base_a365_episodes=3,
            base_a365_score=0,
            base_a365_updated_at="2026-12-24T10:00:00Z",
        )

        al = FakeAniList(
            [
                _make_al(100, 1000, "PLANNING", 0, 0, "Show A"),  # AniList only -> create on A365
                _make_al(
                    200, 2000, "REPEATING", 4, 85, "Show B"
                ),  # A365 moved to ep 5 -> keep REPEATING + 85
                _make_al(
                    400, 4000, "CURRENT", 3, 0, "Show D"
                ),  # Missing on A365 after baseline -> conflict
                # AoT split entries mapping to same series 26139 -> must be skipped safely!
                _make_al(146984, 51535, "COMPLETED", 1, 90, "AoT Part 1"),
                _make_al(162314, None, "COMPLETED", 1, 95, "AoT Part 2"),
            ]
        )
        a365 = FakeAnime365(
            [
                _make_a365(20, "watching", 5, 8, "Show B"),  # Watched ep 5 on Apple TV
                _make_a365(30, "watching", 7, 9, "Show C"),  # A365 only -> create on AniList
                _make_a365(26139, "completed", 2, 9, "AoT Final"),
            ]
        )
        resolver = IdResolver(store, cast(Any, a365), cast(Any, al))
        engine = SyncEngine(store, cast(Any, a365), cast(Any, al), resolver)

        # Dry run makes zero writes.
        preview = await engine.sync(dry_run=True)
        assert preview["summary"]["applied_or_planned"] == 3
        assert preview["summary"]["conflicts"] == 1
        assert preview["summary"]["split_entries_skipped"] == 1
        assert not al.saved_calls and not a365.upsert_calls

        # Live run applies cleanly.
        res = await engine.sync(dry_run=False)
        assert res["summary"]["applied_or_planned"] == 3
        assert res["summary"]["conflicts"] == 1

        # Verify Show B kept REPEATING and decimal score 85 while advancing progress to 5!
        b_save = next(c for c in al.saved_calls if c["media_id"] == 200)
        assert b_save["status"] == "REPEATING"
        assert b_save["progress"] == 5
        assert b_save["score_raw"] == 85

        # Verify Show A created on A365 and Show C created on AniList.
        assert any(c["series_id"] == 10 and c["status"] == "planned" for c in a365.upsert_calls)
        assert any(
            c["media_id"] == 300 and c["progress"] == 7 and c["score_raw"] == 90
            for c in al.saved_calls
        )
        # Show D was NOT deleted on AniList.
        assert not al.deleted_ids
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_resolver_builtin_split_override(tmp_path: Path) -> None:
    store = Store(tmp_path / "res.db")
    await store.open()
    try:
        al = FakeAniList([])
        a365 = FakeAnime365([])
        resolver = IdResolver(store, cast(Any, a365), cast(Any, al))

        part2 = await resolver.resolve(anilist_id=162314)
        assert part2.series_id == 26139
        assert part2.episode_offset == 1
        assert part2.max_episodes == 1
        assert part2.source == "override"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_resolve_many_series_batches_fribb_and_anilist_and_backfills(
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / "bulk_res.db")
    await store.open()
    try:
        await store.upsert_series_batch(
            [
                {"series_id": 1, "anilist_id": 101, "mal_id": 1001, "title_romaji": "Direct"},
                {"series_id": 2, "anilist_id": None, "mal_id": 2002, "title_romaji": "ViaFribb"},
                {"series_id": 3, "anilist_id": None, "mal_id": 3003, "title_romaji": "ViaBatch"},
                {"series_id": 4, "anilist_id": None, "mal_id": 4004, "title_romaji": "ViaBatch2"},
            ]
        )
        await store.replace_fribb_map([{"anilist_id": 202, "mal_id": 2002, "tvdb_id": 99}])

        al = FakeAniList([])
        al.mal_to_al = {3003: 303, 4004: 404}
        a365 = FakeAnime365([])
        resolver = IdResolver(store, cast(Any, a365), cast(Any, al))

        res = await resolver.resolve_many_series([1, 2, 3, 4])
        assert res[1].anilist_id == 101
        assert res[2].anilist_id == 202 and res[2].source == "fribb:mal"
        assert res[3].anilist_id == 303 and res[3].source == "anilist:mal_batch"
        assert res[4].anilist_id == 404 and res[4].source == "anilist:mal_batch"
        # Only ONE batched AniList request for both 3003 and 4004!
        assert len(al.batch_calls) == 1
        assert sorted(al.batch_calls[0]["mal_ids"]) == [3003, 4004]

        # Backfilled into series_index -> second call makes 0 AniList requests!
        row3 = await store.lookup_series_by_id(3)
        assert row3 is not None and row3["anilist_id"] == 303
        await resolver.resolve_many_series([1, 2, 3, 4])
        assert len(al.batch_calls) == 1
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_sync_skips_duplicate_anilist_and_delete_clears_baseline(tmp_path: Path) -> None:
    store = Store(tmp_path / "dup.db")
    await store.open()
    try:
        await store.upsert_series_batch(
            [
                {"series_id": 50, "anilist_id": 500, "mal_id": 5000, "title_romaji": "Dup A"},
                {"series_id": 51, "anilist_id": 500, "mal_id": 5000, "title_romaji": "Dup B"},
                {"series_id": 60, "anilist_id": 600, "mal_id": 6000, "title_romaji": "ToDelete"},
            ]
        )
        await store.upsert_sync_baseline(
            anilist_id=600,
            series_id=60,
            base_al_status="CURRENT",
            base_al_progress=1,
            base_al_score_raw=0,
            base_al_updated_at=100,
            base_a365_status="watching",
            base_a365_episodes=1,
            base_a365_score=0,
            base_a365_updated_at="2026-12-25T00:00:00Z",
        )
        al = FakeAniList([_make_al(600, 6000, "CURRENT", 1, 0, "ToDelete")])
        a365 = FakeAnime365(
            [
                _make_a365(50, "watching", 2, 0, "Dup A"),
                _make_a365(51, "completed", 12, 0, "Dup B"),
                _make_a365(60, "watching", 1, 0, "ToDelete"),
            ]
        )
        resolver = IdResolver(store, cast(Any, a365), cast(Any, al))
        engine = SyncEngine(store, cast(Any, a365), cast(Any, al), resolver)

        res = await engine.sync(dry_run=True)
        assert res["summary"]["split_entries_skipped"] == 2
        assert res["summary"]["applied_or_planned"] == 0

        del_res = await engine.atomic_update(anilist_id=600, delete=True, target="both")
        assert del_res["errors"] == {}
        assert (600, 60) not in await store.get_all_sync_baselines()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_watchability_studio_pref_merge_sampling_and_merged_list_in_sync(
    tmp_path: Path,
) -> None:
    from anime365_cli.anime365_client import Series, Translation
    from anime365_cli.config import Settings
    from anime365_cli.runtime import AppContext
    from anime365_cli.service import Anime365Service
    from anime365_cli.subtitles import SubtitleEngine
    from anime365_cli.watchability import WatchabilityEngine, _merge_studio_pref

    # 1. Explicit translation_type override must NOT leak pref author_pattern from another type.
    pref = {
        "translation_type": "voiceRu",
        "author_pattern": "StudioBand",
        "quality_type": "bd",
        "min_height": 1080,
    }
    t, a, q, h = _merge_studio_pref(pref, translation_type="subJa")
    assert t == "subJa" and a is None and q == "bd" and h == 1080
    t2, a2, _, _ = _merge_studio_pref(pref, translation_type="voiceRu")
    assert t2 == "voiceRu" and a2 == "StudioBand"

    # 2. Long >120 ep series is sampled cleanly & resolve_stream_or_play honors al:<id> pref.
    class FakeWatchA365:
        has_token = False

        def __init__(self) -> None:
            self.fetched_ep_ids: list[int] = []

        async def get_series_by_id(self, series_id: int, **_: Any) -> Series:
            eps = [_ep(1000 + i, str(i), "tv", 1) for i in range(1, 201)]
            return Series(id=series_id, isAiring=1, episodes=eps)

        async def get_translations_for_episodes(
            self, episode_ids: list[int], **_: Any
        ) -> list[Translation]:
            self.fetched_ep_ids = list(episode_ids)
            return [
                Translation(
                    id=10,
                    seriesId=99,
                    episodeId=episode_ids[0],
                    type="voiceRu",
                    qualityType="bd",
                    height=1080,
                    priority=50,
                    authorsSummary="StudioBand",
                    url="https://example.com/10",
                ),
                Translation(
                    id=11,
                    seriesId=99,
                    episodeId=episode_ids[0],
                    type="subRu",
                    qualityType="bd",
                    height=1080,
                    priority=100,
                    authorsSummary="YakuSub",
                    url="https://example.com/11",
                ),
            ]

        def public_subtitle_url(self, tid: int, fmt: str = "ass") -> str:
            return f"https://example.com/{fmt}/{tid}"

    settings = Settings(data_dir=tmp_path, use_keyring=False)
    store = Store(settings.db_path)
    await store.open()
    try:
        fake_a365 = FakeWatchA365()
        fake_al = FakeAniList([])
        resolver = IdResolver(store, cast(Any, fake_a365), cast(Any, fake_al))
        subs = SubtitleEngine(settings, store, cast(Any, fake_a365))
        watch = WatchabilityEngine(
            settings,
            store,
            cast(Any, fake_a365),
            cast(Any, fake_al),
            resolver,
            subs,
        )

        matrix = await watch.get_series_release_matrix(99)
        assert matrix["total_main_episodes"] == 200
        assert matrix["sampled"] is True
        assert matrix["sampled_episodes_count"] == 40
        assert len(fake_a365.fetched_ep_ids) == 40

        await store.set_studio_pref(
            "al:154587", translation_type="voiceRu", author_pattern="StudioBand"
        )
        stream = await watch.resolve_stream_or_play(
            series_id=99, mal_id=None, anilist_id=154587, episode_number=1
        )
        assert stream["translation"]["translation_id"] == 10

        # 3. get_my_lists(source="merged") REPEATING + watching is in_sync, score mismatch is not.
        await store.upsert_series_batch(
            [
                {"series_id": 20, "anilist_id": 200, "mal_id": 2000, "title_romaji": "Rewatch"},
                {"series_id": 21, "anilist_id": 201, "mal_id": 2001, "title_romaji": "ScoreDiff"},
            ]
        )
        al2 = FakeAniList(
            [
                _make_al(200, 2000, "REPEATING", 4, 85, "Rewatch"),
                _make_al(201, 2001, "COMPLETED", 12, 90, "ScoreDiff"),
            ]
        )
        a365_2 = FakeAnime365(
            [
                _make_a365(20, "watching", 4, 8, "Rewatch"),
                _make_a365(21, "completed", 12, 7, "ScoreDiff"),
            ]
        )
        ctx = AppContext(
            settings=settings,
            store=store,
            a365=cast(Any, a365_2),
            anilist=cast(Any, al2),
        )
        svc = Anime365Service(ctx)
        merged = await svc.get_my_lists(source="merged")
        by_id = {it["anilist_id"]: it for it in merged["items"]}
        assert by_id[200]["in_sync"] is True
        assert by_id[201]["in_sync"] is False
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_resolve_stream_or_play_attaches_subs_on_cold_cache_and_dual_subs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from anime365.errors import Anime365Error

    from anime365_cli import watchability as watch_mod
    from anime365_cli.anime365_client import (
        EmbedTranslation,
        Series,
        StreamOption,
        Translation,
    )
    from anime365_cli.config import Settings
    from anime365_cli.subtitles import SubtitleEngine
    from anime365_cli.watchability import WatchabilityEngine, _build_player_cmd

    sample_ass = (
        "[Script Info]\nScriptType: v4.00+\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,"
        "0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,Привет\n"
    )

    class FakePlaybackA365:
        has_token = True

        def __init__(self) -> None:
            self.fail_ass_ids: set[int] = set()

        async def get_series_by_id(self, series_id: int, **_: Any) -> Series:
            return Series(id=series_id, isAiring=0, episodes=[_ep(52687, "1", "ova", 1)])

        async def get_translations_for_episodes(
            self, episode_ids: list[int], **_: Any
        ) -> list[Translation]:
            return [
                Translation(
                    id=4275795,
                    seriesId=866,
                    episodeId=episode_ids[0],
                    type="subRu",
                    qualityType="bd",
                    height=720,
                    authorsSummary="Shift",
                    url="https://smotret-anime.co/watch/1",
                ),
                Translation(
                    id=4275799,
                    seriesId=866,
                    episodeId=episode_ids[0],
                    type="subEn",
                    qualityType="bd",
                    height=720,
                    authorsSummary="CBT",
                    url="https://smotret-anime.co/watch/2",
                ),
            ]

        async def fetch_subtitle_text(self, tid: int, *, fmt: str = "ass") -> tuple[str, str]:
            if tid in self.fail_ass_ids:
                raise Anime365Error(404, "hardsub only")
            return sample_ass, f"https://smotret-anime.app/translations/{fmt}/{tid}"

        async def get_translation_embed(self, translation_id: int) -> EmbedTranslation:
            return EmbedTranslation(
                embedUrl=f"https://smotret-anime.co/translations/embed/{translation_id}",
                stream=[StreamOption(height=720, urls=["https://cdn.example/ep1.mp4"])],
            )

        def public_subtitle_url(self, tid: int, fmt: str = "ass") -> str:
            return f"https://smotret-anime.app/translations/{fmt}/{tid}"

    # Unit-check player CLI builder directly (no --mpv-sub-files-append or --secondary-sub-file).
    assert _build_player_cmd(
        "iina",
        "/usr/local/bin/iina",
        ["https://cdn/v.mp4"],
        primary_sub_path="/a/1.ass",
        secondary_sub_path="/b/2.ass",
        start_sec=416.3,
        paused=True,
    ) == [
        "/usr/local/bin/iina",
        "--no-stdin",
        f"--mpv-sub-files=/a/1.ass{os.pathsep}/b/2.ass",
        "--mpv-sid=1",
        "--mpv-secondary-sid=2",
        "--mpv-resume-playback=no",
        "--mpv-start=416.3",
        "-pauseWhenOpen",
        "YES",
        "--mpv-pause=yes",
        "https://cdn/v.mp4",
    ]
    assert _build_player_cmd(
        "mpv",
        "/usr/local/bin/mpv",
        ["https://cdn/v.mp4"],
        primary_sub_path="/a/1.ass",
        secondary_sub_path="/b/2.ass",
        start_sec=0.0,
        paused=True,
    ) == [
        "/usr/local/bin/mpv",
        "--sub-file=/a/1.ass",
        "--sub-file=/b/2.ass",
        "--sid=1",
        "--secondary-sid=2",
        "--no-resume-playback",
        "--start=0",
        "--pause=yes",
        "https://cdn/v.mp4",
    ]

    launched_cmds: list[list[str]] = []

    def fake_popen(cmd: list[str], **_: Any) -> Any:
        launched_cmds.append(list(cmd))
        return object()

    monkeypatch.setattr(watch_mod.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        watch_mod.shutil,
        "which",
        lambda name: f"/fake/{Path(name).name}",
    )

    settings = Settings(data_dir=tmp_path, use_keyring=False)
    store = Store(settings.db_path)
    await store.open()
    try:
        fake_a365 = FakePlaybackA365()
        fake_al = FakeAniList([])
        resolver = IdResolver(store, cast(Any, fake_a365), cast(Any, fake_al))
        subs = SubtitleEngine(settings, store, cast(Any, fake_a365))
        watch = WatchabilityEngine(
            settings,
            store,
            cast(Any, fake_a365),
            cast(Any, fake_al),
            resolver,
            subs,
        )

        # Cold cache: first-ever launch in IINA MUST attach the downloaded .ass file!
        res_iina = await watch.resolve_stream_or_play(
            series_id=866,
            mal_id=None,
            anilist_id=8577,
            episode_number=1,
            translation_id=4275795,
            start_time="06:56.3",
            paused=True,
            launch_player="iina",
        )
        expected_ru = str(settings.subs_dir / "4275795.ass")
        assert res_iina["playback"]["launched"] is True
        assert res_iina["playback"]["primary_sub"] == expected_ru
        assert res_iina["playback"]["start_time"] == "06:56.3"
        assert res_iina["playback"]["paused"] is True
        assert Path(expected_ru).is_file()
        assert f"--mpv-sub-files={expected_ru}" in launched_cmds[-1]
        assert "--mpv-sid=1" in launched_cmds[-1]
        assert "--mpv-resume-playback=no" in launched_cmds[-1]
        assert "--mpv-start=416.3" in launched_cmds[-1]
        assert "-pauseWhenOpen" in launched_cmds[-1]
        assert "YES" in launched_cmds[-1]
        assert "--mpv-pause=yes" in launched_cmds[-1]

        # Browser launch with --at/--pause records clear non-fatal note
        res_browser = await watch.resolve_stream_or_play(
            series_id=866,
            mal_id=None,
            anilist_id=8577,
            episode_number=1,
            translation_id=4275795,
            start_time="06:56",
            paused=True,
            launch_player="browser",
        )
        assert res_browser["playback"]["launched"] is True
        assert res_browser["playback"]["start_time"] == "06:56"
        assert res_browser["playback"]["paused"] is True
        assert "videojs" in res_browser["playback"]["note"]

        # --player none with --at/--pause explains those flags only apply to iina/mpv
        res_none = await watch.resolve_stream_or_play(
            series_id=866,
            episode_number=1,
            translation_id=4275795,
            start_time="06:56",
            paused=True,
            launch_player="none",
        )
        assert res_none["playback"]["launched"] is False
        assert res_none["playback"]["start_time"] == "06:56"
        assert res_none["playback"]["paused"] is True
        assert "iina or mpv" in res_none["playback"]["note"]

        # Invalid --at raises ValueError before network calls
        with pytest.raises(ValueError):
            await watch.resolve_stream_or_play(
                series_id=866,
                episode_number=1,
                translation_id=4275795,
                start_time="not-a-timestamp",
                launch_player="none",
            )

        # Delete cached raw file on disk -> dual-sub launch in mpv re-downloads primary + secondary.
        Path(expected_ru).unlink()
        res_mpv = await watch.resolve_stream_or_play(
            series_id=866,
            mal_id=None,
            anilist_id=8577,
            episode_number=1,
            translation_id=4275795,
            secondary_sub_lang="subEn",
            start_time="06:56.3",
            paused=True,
            launch_player="mpv",
        )
        expected_en = str(settings.subs_dir / "4275799.ass")
        assert res_mpv["playback"]["primary_sub"] == expected_ru
        assert res_mpv["playback"]["secondary_sub"] == expected_en
        assert res_mpv["playback"]["start_time"] == "06:56.3"
        assert res_mpv["playback"]["paused"] is True
        assert Path(expected_ru).is_file() and Path(expected_en).is_file()
        assert f"--sub-file={expected_ru}" in launched_cmds[-1]
        assert f"--sub-file={expected_en}" in launched_cmds[-1]
        assert "--sid=1" in launched_cmds[-1]
        assert "--secondary-sid=2" in launched_cmds[-1]
        assert "--no-resume-playback" in launched_cmds[-1]
        assert "--start=416.3" in launched_cmds[-1]
        assert "--pause=yes" in launched_cmds[-1]

        # When softsub download fails (e.g., hardsub 404), surface subtitle_error clearly.
        Path(expected_ru).unlink()
        fake_a365.fail_ass_ids.add(4275795)
        res_err = await watch.resolve_stream_or_play(
            series_id=866,
            mal_id=None,
            anilist_id=8577,
            episode_number=1,
            translation_id=4275795,
            launch_player="iina",
        )
        assert res_err["playback"]["launched"] is True
        assert res_err["playback"]["primary_sub"] is None
        assert "hardsub only" in res_err["playback"]["subtitle_error"]
        # Default include_streams="none" must omit huge raw CDN URLs from output!
        assert "urls" not in (res_iina["stream"] or {})
        assert res_iina["stream"]["available_heights"] == [720]
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_merged_diff_filters_compact_sync_releases_watch_urls_and_audio_clip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from anime365_cli import watchability as watch_mod
    from anime365_cli.anime365_client import (
        EmbedTranslation,
        Series,
        StreamOption,
        Translation,
    )
    from anime365_cli.config import Settings
    from anime365_cli.runtime import AppContext
    from anime365_cli.service import Anime365Service

    class FakeRichA365(FakeAnime365):
        async def get_series_by_id(self, series_id: int, **_: Any) -> Series:
            return Series(
                id=series_id,
                isAiring=0,
                numberOfEpisodes=2,
                url=f"https://smotret-anime.co/catalog/s-{series_id}",
                episodes=[_ep(5001, "1", "ova", 1), _ep(5002, "2", "ova", 1)],
            )

        async def get_translations_for_episodes(
            self, episode_ids: list[int], **_: Any
        ) -> list[Translation]:
            trs: list[Translation] = []
            for eid in episode_ids:
                for i in range(12):
                    trs.append(
                        Translation(
                            id=eid * 100 + i,
                            seriesId=866,
                            episodeId=eid,
                            type="subRu" if i < 10 else "raw",
                            qualityType="bd" if i % 2 == 0 else "tv",
                            height=1080 if i % 2 == 0 else 720,
                            authorsSummary=f"Studio{i}",
                            url=f"https://smotret-anime.co/watch/{eid}/{i}",
                        )
                    )
            return trs

        async def get_translation_embed(self, translation_id: int) -> EmbedTranslation:
            return EmbedTranslation(
                embedUrl=f"https://smotret-anime.co/translations/embed/{translation_id}",
                stream=[
                    StreamOption(height=1080, urls=["https://cdn.example/1080.mp4?" + "a" * 800]),
                    StreamOption(height=360, urls=["https://cdn.example/360.mp4?" + "b" * 800]),
                ],
            )

        async def get_my_anime_list_entry(self, series_id: int) -> Any:
            return self.entries.get(series_id)

        async def search_series(self, **_: Any) -> list[Any]:
            return []

        def public_subtitle_url(self, tid: int, fmt: str = "ass") -> str:
            return f"https://smotret-anime.app/translations/{fmt}/{tid}"

    class FakeRichAL(FakeAniList):
        async def search_media(self, **_: Any) -> dict[str, Any]:
            return {
                "page": 1,
                "has_next_page": False,
                "media": [
                    {
                        "id": 6987,
                        "idMal": 6987,
                        "title": {"romaji": "Aki-Sora", "english": None},
                        "format": "OVA",
                        "status": "FINISHED",
                        "episodes": 1,
                        "mediaListEntry": {"status": "COMPLETED", "progress": 1, "score": 70},
                    }
                ],
            }

        async def get_media_details(self, **_: Any) -> dict[str, Any] | None:
            return {
                "id": 8577,
                "idMal": 8577,
                "title": {"romaji": "Aki-Sora: Yume no Naka"},
                "format": "OVA",
                "status": "FINISHED",
                "episodes": 2,
                "mediaListEntry": None,
            }

    settings = Settings(
        data_dir=tmp_path,
        use_keyring=False,
        _anime365_token_override="tok",
        _anilist_token_override="tok",
    )
    store = Store(settings.db_path)
    await store.open()
    await store.upsert_series_batch(
        [
            {"series_id": 10, "anilist_id": 100, "mal_id": 1000, "title_romaji": "Synced"},
            {"series_id": 20, "anilist_id": 200, "mal_id": 2000, "title_romaji": "DiffShow"},
            {"series_id": 30, "anilist_id": 300, "mal_id": 3000, "title_romaji": "OnlyAL"},
            {"series_id": 40, "anilist_id": 400, "mal_id": 4000, "title_romaji": "OnlyA365"},
            {"series_id": 50, "anilist_id": 500, "mal_id": 5000, "title_romaji": "SplitShow"},
            {"series_id": 866, "anilist_id": 8577, "mal_id": 8577, "title_romaji": "Aki-Sora 2"},
        ]
    )
    await store.set_meta("catalog_last_after_id", "48131")

    al = FakeRichAL(
        [
            _make_al(100, 1000, "COMPLETED", 12, 80, "Synced"),
            _make_al(200, 2000, "COMPLETED", 12, 90, "DiffShow"),
            _make_al(300, 3000, "PLANNING", 0, 0, "OnlyAL"),
            _make_al(500, 5000, "COMPLETED", 1, 80, "Split Part 1"),
            _make_al(501, 5000, "DROPPED", 6, 50, "Split Part 2"),
        ]
    )
    a365 = FakeRichA365(
        [
            _make_a365(10, "completed", 12, 8, "Synced"),
            _make_a365(20, "watching", 7, 0, "DiffShow"),
            _make_a365(40, "planned", 0, 0, "OnlyA365"),
            _make_a365(50, "watching", 7, 0, "SplitShow"),
        ]
    )
    ctx = AppContext(settings=settings, store=store, a365=cast(Any, a365), anilist=cast(Any, al))
    svc = Anime365Service(ctx)

    try:
        # 1. get_my_lists summary_by_category + only_out_of_sync (compact default & full)
        cat = await svc.get_my_lists(source="merged", summary_by_category=True)
        assert cat["summary"]["in_sync"] == 1
        assert cat["summary"]["both_diff"] == 1
        assert cat["summary"]["only_anilist"] == 1
        assert cat["summary"]["only_anime365"] == 1
        assert cat["summary"]["split"] == 2
        assert cat["categories"]["both_diff"]["total"] == 1
        assert "DiffShow" in cat["categories"]["both_diff"]["items"][0]

        only_diff_compact = await svc.get_my_lists(source="merged", only_out_of_sync=True)
        assert only_diff_compact["total"] == 5
        assert all(isinstance(it, str) for it in only_diff_compact["items"])

        only_diff_full = await svc.get_my_lists(
            source="merged", only_out_of_sync=True, compact=False
        )
        assert only_diff_full["total"] == 5
        assert all(not it["in_sync"] for it in only_diff_full["items"])

        # 2. sync_lists compact (default) vs none vs full
        s_compact = await svc.sync_lists(dry_run=True, conflict_policy="manual")
        assert s_compact["summary"]["actions_by_kind"] == {
            "create_on_a365": 1,
            "create_on_anilist": 1,
        }
        assert isinstance(s_compact["actions"][0], str)

        s_none = await svc.sync_lists(dry_run=True, include_actions="none")
        assert "actions" not in s_none

        # 3. search_anime includes catalog_index + my_list
        sr = await svc.search_anime(query="Aki Sora", source="anilist")
        assert sr["catalog_index"] == {"indexed": 6, "max_series_id": 48131}
        assert sr["anilist"]["items"][0]["my_list"]["status"] == "COMPLETED"

        # 4. get_anime attaches watch_urls directly on short OVA episodes
        ga = await svc.get_anime(series_id=866)
        eps = ga["anime365"]["episodes"]
        assert len(eps) == 2
        assert "subRu" in eps[0]["watch_urls"] and "subRu" in eps[1]["watch_urls"]

        # 5. get_episode_releases compact caps groups and shrinks payload vs full
        rel_c = await svc.get_episode_releases(
            series_id=866, episode_number=1, include_aniskip=False
        )
        rel_f = await svc.get_episode_releases(
            series_id=866, episode_number=1, include_aniskip=False, compact=False
        )
        assert len(rel_c["groups"]["subRu"]) == 8
        assert rel_c["group_totals"]["subRu"] == 10
        assert rel_c["truncated_groups"]["subRu"] == 2
        assert len(json.dumps(rel_c)) < len(json.dumps(rel_f))

        # 6. resolve_stream_or_play include_streams modes
        rs_none = await svc.resolve_stream_or_play(series_id=866, episode_number=1)
        assert rs_none["stream"] is None
        rs_best = await svc.resolve_stream_or_play(
            series_id=866, episode_number=1, include_streams="best"
        )
        assert len(rs_best["stream"]["streams"]) == 1
        assert rs_best["stream"]["streams"][0]["height"] == 1080

        # 7. get_stream_url lowest vs best
        su_low = await svc.get_stream_url(series_id=866, episode_number=1, lowest=True)
        assert su_low["height"] == 360
        assert "360.mp4" in su_low["url"]
        su_hi = await svc.get_stream_url(series_id=866, episode_number=1, lowest=False)
        assert su_hi["height"] == 1080
        assert "1080.mp4" in su_hi["url"]

        # 8. extract_audio_clip picks lowest-height stream (360p) & runs ffmpeg cleanly
        ffmpeg_cmds: list[list[str]] = []

        class FakeProc:
            returncode = 0
            stderr = ""

        def fake_run(cmd: list[str], **_: Any) -> FakeProc:
            ffmpeg_cmds.append(list(cmd))
            Path(cmd[-1]).write_bytes(b"ID3fake-mp3-data")
            return FakeProc()

        monkeypatch.setattr(watch_mod.shutil, "which", lambda _: "/usr/bin/ffmpeg")
        monkeypatch.setattr(watch_mod.subprocess, "run", fake_run)

        clip = await svc.extract_audio_clip(
            series_id=866,
            episode_number=1,
            start_time="12:19",
            duration_sec=10,
            translation_type="raw",
        )
        assert Path(clip["path"]).is_file()
        assert clip["bytes"] == len(b"ID3fake-mp3-data")
        assert clip["start_time"] == "12:19"
        # Verify it selected the lowest-bandwidth 360p stream for -vn extraction
        assert any("360.mp4" in arg for arg in ffmpeg_cmds[-1])
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_sync_refreshes_stale_baseline_when_already_equal_and_avoids_redundant_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(tmp_path / "stale_base.db")
    await store.open()
    try:
        await store.upsert_series_batch(
            [
                {"series_id": 10, "anilist_id": 100, "mal_id": 1000, "title_romaji": "Show A"},
                {"series_id": 20, "anilist_id": 200, "mal_id": 2000, "title_romaji": "Show B"},
            ]
        )
        # Seed baselines at ep 4 (Show A) and decimal score 80 (Show B).
        await store.upsert_sync_baseline(
            anilist_id=100,
            series_id=10,
            base_al_status="CURRENT",
            base_al_progress=4,
            base_al_score_raw=0,
            base_al_updated_at=100,
            base_a365_status="watching",
            base_a365_episodes=4,
            base_a365_score=0,
            base_a365_updated_at="2026-12-25T10:00:00Z",
        )
        await store.upsert_sync_baseline(
            anilist_id=200,
            series_id=20,
            base_al_status="CURRENT",
            base_al_progress=6,
            base_al_score_raw=80,
            base_al_updated_at=100,
            base_a365_status="watching",
            base_a365_episodes=6,
            base_a365_score=8,
            base_a365_updated_at="2026-12-25T10:00:00Z",
        )

        # Externally updated outside CLI:
        # - Show A advanced on BOTH platforms to ep 5.
        # - Show B decimal score changed on AniList 80 -> 85 (still rounds to 8 on Anime365).
        al = FakeAniList(
            [
                _make_al(100, 1000, "CURRENT", 5, 0, "Show A"),
                _make_al(200, 2000, "CURRENT", 6, 85, "Show B"),
            ]
        )
        a365 = FakeAnime365(
            [
                _make_a365(10, "watching", 5, 0, "Show A"),
                _make_a365(20, "watching", 6, 8, "Show B"),
            ]
        )
        resolver = IdResolver(store, cast(Any, a365), cast(Any, al))
        engine = SyncEngine(store, cast(Any, a365), cast(Any, al), resolver)

        baseline_writes: list[tuple[int, int]] = []
        orig_upsert = store.upsert_sync_baseline

        async def _counting_upsert(**kwargs: Any) -> None:
            baseline_writes.append((int(kwargs["anilist_id"]), int(kwargs["series_id"])))
            await orig_upsert(**kwargs)

        monkeypatch.setattr(store, "upsert_sync_baseline", _counting_upsert)

        # Dry run must NOT touch sync_baseline.
        preview = await engine.sync(dry_run=True)
        assert preview["summary"]["unchanged"] == 2
        assert preview["summary"]["applied_or_planned"] == 0
        assert baseline_writes == []

        # Live sync refreshes both stale baselines without writing to either API.
        first = await engine.sync(dry_run=False)
        assert first["summary"]["unchanged"] == 2
        assert first["summary"]["applied_or_planned"] == 0
        assert not al.saved_calls and not a365.upsert_calls
        assert sorted(baseline_writes) == [(100, 10), (200, 20)]

        baselines = await store.get_all_sync_baselines()
        assert baselines[(100, 10)]["base_al_progress"] == 5
        assert baselines[(100, 10)]["base_a365_episodes"] == 5
        assert baselines[(200, 20)]["base_al_score_raw"] == 85

        # Second noop sync performs zero SQLite baseline writes.
        baseline_writes.clear()
        second = await engine.sync(dry_run=False)
        assert second["summary"]["unchanged"] == 2
        assert baseline_writes == []

        # Subsequent A365-only status change at the same ep fast-forwards to AniList
        # (instead of being misclassified as a 2-sided conflict where AniList overwrites A365).
        a365.entries[10] = _make_a365(10, "on_hold", 5, 0, "Show A")
        a365.entries[20] = _make_a365(20, "on_hold", 6, 8, "Show B")
        third = await engine.sync(dry_run=False)
        assert third["summary"]["applied_or_planned"] == 2
        assert third["summary"]["actions_by_kind"] == {"update_anilist": 2}
        assert al.entries[100]["status"] == "PAUSED"
        assert al.entries[200]["status"] == "PAUSED"
        assert al.entries[200]["score"] == 85
        assert not a365.upsert_calls
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_sync_higher_progress_repeating_conflicts_and_converges(tmp_path: Path) -> None:
    store = Store(tmp_path / "repeat_conv.db")
    await store.open()
    try:
        await store.upsert_series_batch(
            [
                {"series_id": 10, "anilist_id": 100, "mal_id": 1000, "title_romaji": "Rewatch AL"},
                {
                    "series_id": 15,
                    "anilist_id": 150,
                    "mal_id": 1500,
                    "title_romaji": "Rewatch A365",
                },
                {
                    "series_id": 20,
                    "anilist_id": 200,
                    "mal_id": 2000,
                    "title_romaji": "Rewatch Pause",
                },
                {
                    "series_id": 30,
                    "anilist_id": 300,
                    "mal_id": 3000,
                    "title_romaji": "AutoComplete",
                },
            ]
        )

        class AutoCompleteAniList(FakeAniList):
            async def save_list_entry(self, media_id: int, **kwargs: Any) -> dict[str, Any]:
                saved = await super().save_list_entry(media_id, **kwargs)
                if media_id == 300 and saved.get("progress") == 12:
                    saved["status"] = "COMPLETED"
                return saved

        al = AutoCompleteAniList(
            [
                _make_al(100, 1000, "REPEATING", 3, 90, "Rewatch AL"),
                _make_al(150, 1500, "COMPLETED", 12, 90, "Rewatch A365"),
                _make_al(200, 2000, "REPEATING", 2, 80, "Rewatch Pause"),
                _make_al(300, 3000, "CURRENT", 10, 80, "AutoComplete"),
            ]
        )
        a365 = FakeAnime365(
            [
                _make_a365(10, "completed", 12, 9, "Rewatch AL"),
                _make_a365(15, "rewatching", 3, 9, "Rewatch A365"),
                _make_a365(20, "on_hold", 5, 8, "Rewatch Pause"),
                _make_a365(30, "watching", 12, 0, "AutoComplete"),
            ]
        )
        resolver = IdResolver(store, cast(Any, a365), cast(Any, al))
        engine = SyncEngine(store, cast(Any, a365), cast(Any, al), resolver)

        first = await engine.sync(dry_run=False, conflict_policy="higher_progress")
        assert first["summary"]["conflicts"] == 2
        assert {c["anilist_id"] for c in first["conflicts"]} == {100, 150}
        # Neither rewatch-vs-completed entry was clobbered on either platform.
        assert al.entries[100]["status"] == "REPEATING" and al.entries[100]["progress"] == 3
        assert a365.entries[10].status == "completed" and a365.entries[10].episodes == 12
        assert al.entries[150]["status"] == "COMPLETED" and al.entries[150]["progress"] == 12
        assert a365.entries[15].status == "rewatching" and a365.entries[15].episodes == 3

        # Non-completed A365 divergence merges REPEATING <-> watching cleanly.
        assert first["summary"]["applied_or_planned"] == 2
        assert al.entries[200]["status"] == "REPEATING"
        assert al.entries[200]["progress"] == 5
        assert a365.entries[20].status == "watching"

        # AniList server-side auto-completion (CURRENT -> COMPLETED at ep 12) propagates to A365
        # in the same run instead of bouncing on the next tick.
        assert al.entries[300]["status"] == "COMPLETED"
        assert a365.entries[30].status == "completed"
        assert a365.entries[30].episodes == 12

        # Next daemon tick must be a pure noop for merged entries (no infinite write loop).
        al.saved_calls.clear()
        a365.upsert_calls.clear()
        second = await engine.sync(dry_run=False, conflict_policy="higher_progress")
        assert second["summary"]["applied_or_planned"] == 0
        assert second["summary"]["unchanged"] == 2
        assert second["summary"]["conflicts"] == 2
        assert not al.saved_calls and not a365.upsert_calls
    finally:
        await store.close()


def test_plan_anilist_progress_steps_covers_jumps_completions_rewatches_and_guards() -> None:
    # No progress, regression, unchanged, or +1 -> no intermediate steps.
    assert (
        plan_anilist_progress_steps(
            prev_progress=8, prev_status="CURRENT", target_progress=None, target_status="CURRENT"
        )
        == []
    )
    assert (
        plan_anilist_progress_steps(
            prev_progress=8, prev_status="CURRENT", target_progress=9, target_status="CURRENT"
        )
        == []
    )
    assert (
        plan_anilist_progress_steps(
            prev_progress=8, prev_status="CURRENT", target_progress=5, target_status="CURRENT"
        )
        == []
    )
    assert (
        plan_anilist_progress_steps(
            prev_progress=0, prev_status=None, target_progress=1, target_status="CURRENT"
        )
        == []
    )

    # Standard watching jumps (small +2, medium +3, huge +52) -> O(1) start step [prev + 1].
    assert plan_anilist_progress_steps(
        prev_progress=8, prev_status="CURRENT", target_progress=10, target_status="CURRENT"
    ) == [(9, "CURRENT")]
    assert plan_anilist_progress_steps(
        prev_progress=3, prev_status="CURRENT", target_progress=6, target_status=None
    ) == [(4, None)]
    assert plan_anilist_progress_steps(
        prev_progress=1036, prev_status="CURRENT", target_progress=1088, target_status="CURRENT"
    ) == [(1037, "CURRENT")]
    assert plan_anilist_progress_steps(
        prev_progress=0, prev_status="PLANNING", target_progress=3, target_status=None
    ) == [(1, "CURRENT")]

    # Completing from prev > 0 closes watched range at penultimate ep before `completed` post.
    assert plan_anilist_progress_steps(
        prev_progress=8,
        prev_status="CURRENT",
        target_progress=12,
        target_status="COMPLETED",
        total_episodes=12,
    ) == [(9, "CURRENT"), (11, "CURRENT")]
    assert plan_anilist_progress_steps(
        prev_progress=10,
        prev_status="CURRENT",
        target_progress=12,
        target_status=None,
        total_episodes=12,
    ) == [(11, None)]
    # Overshoot above total_episodes clamps penultimate step safely below completion threshold.
    assert plan_anilist_progress_steps(
        prev_progress=8,
        prev_status="CURRENT",
        target_progress=15,
        target_status=None,
        total_episodes=12,
    ) == [(9, None), (11, None)]
    assert (
        plan_anilist_progress_steps(
            prev_progress=11,
            prev_status="CURRENT",
            target_progress=15,
            target_status=None,
            total_episodes=12,
        )
        == []
    )

    # Adding a show from 0 directly as COMPLETED/PAUSED/DROPPED or PLANNING skips watched steps.
    for st in ("COMPLETED", "PAUSED", "DROPPED", "PLANNING"):
        assert (
            plan_anilist_progress_steps(
                prev_progress=0, prev_status=None, target_progress=12, target_status=st
            )
            == []
        )

    # Pausing or dropping after an active jump records the watched range first.
    assert plan_anilist_progress_steps(
        prev_progress=5, prev_status="CURRENT", target_progress=8, target_status="PAUSED"
    ) == [(6, "CURRENT"), (8, "CURRENT")]
    assert plan_anilist_progress_steps(
        prev_progress=5, prev_status="REPEATING", target_progress=8, target_status="DROPPED"
    ) == [(6, "REPEATING"), (8, "REPEATING")]

    # Starting a rewatch from COMPLETED resets baseline to 0 so 1..target steps cleanly.
    assert plan_anilist_progress_steps(
        prev_progress=12,
        prev_status="COMPLETED",
        target_progress=4,
        target_status="REPEATING",
        total_episodes=12,
    ) == [(1, "REPEATING")]

    # Never transiently demote COMPLETED or revive PAUSED/DROPPED entries.
    for st in (None, "COMPLETED", "PAUSED", "DROPPED"):
        assert (
            plan_anilist_progress_steps(
                prev_progress=12, prev_status="COMPLETED", target_progress=15, target_status=st
            )
            == []
        )
    for prev_st in ("PAUSED", "DROPPED"):
        for target_st in (None, "PAUSED", "DROPPED"):
            assert (
                plan_anilist_progress_steps(
                    prev_progress=4, prev_status=prev_st, target_progress=8, target_status=target_st
                )
                == []
            )

    # Explicitly switching REPEATING -> CURRENT across a jump uses CURRENT on the intermediate step.
    assert plan_anilist_progress_steps(
        prev_progress=2, prev_status="REPEATING", target_progress=5, target_status="CURRENT"
    ) == [(3, "CURRENT")]


@pytest.mark.asyncio
async def test_atomic_update_and_sync_step_anilist_progress_jumps(tmp_path: Path) -> None:
    store = Store(tmp_path / "seq.db")
    await store.open()
    try:
        await store.upsert_series_batch(
            [
                {"series_id": 8762, "anilist_id": 21, "mal_id": 21, "title_romaji": "ONE PIECE"},
                {
                    "series_id": 100,
                    "anilist_id": 1001,
                    "mal_id": 1001,
                    "title_romaji": "Short Show",
                },
                {
                    "series_id": 200,
                    "anilist_id": 2002,
                    "mal_id": 2002,
                    "title_romaji": "Sync Jump",
                },
            ]
        )

        op = _make_al(21, 21, "CURRENT", 8, 0, "ONE PIECE")
        op["media"]["episodes"] = None
        short = _make_al(1001, 1001, "CURRENT", 8, 0, "Short Show")
        short["media"]["episodes"] = 12
        sync_jump = _make_al(2002, 2002, "CURRENT", 4, 0, "Sync Jump")
        sync_jump["media"]["episodes"] = 24

        al = FakeAniList([op, short, sync_jump])
        a365 = FakeAnime365(
            [
                _make_a365(8762, "watching", 8, 0, "ONE PIECE"),
                _make_a365(100, "watching", 8, 0, "Short Show"),
                _make_a365(200, "watching", 7, 0, "Sync Jump"),
            ]
        )
        await store.upsert_sync_baseline(
            anilist_id=2002,
            series_id=200,
            base_al_status="CURRENT",
            base_al_progress=4,
            base_al_score_raw=0,
            base_al_updated_at=1700000000,
            base_a365_status="watching",
            base_a365_episodes=4,
            base_a365_score=0,
            base_a365_updated_at="2026-12-25T10:00:00Z",
        )
        resolver = IdResolver(store, cast(Any, a365), cast(Any, al))
        engine = SyncEngine(
            store, cast(Any, a365), cast(Any, al), resolver, progress_step_delay=0.0
        )

        # 1. atomic_update jump 8 -> 10 sends [9, 10] to AniList, single 10 to Anime365.
        r1 = await engine.atomic_update(anilist_id=21, progress=10, status="CURRENT")
        assert r1["errors"] == {}
        assert r1["anilist_progress_steps"] == [9, 10]
        assert [(c["progress"], c["status"]) for c in al.saved_calls] == [
            (9, "CURRENT"),
            (10, "CURRENT"),
        ]
        assert [c["episodes"] for c in a365.upsert_calls] == [10]

        # 2. atomic_update auto-completing jump 8 -> 12 on 12-ep show sends [9, 11, 12],
        #    attaching score_raw and notes ONLY on the final call.
        al.saved_calls.clear()
        a365.upsert_calls.clear()
        r2 = await engine.atomic_update(
            anilist_id=1001, progress=12, score_raw=85, notes="Great finale"
        )
        assert r2["anilist_progress_steps"] == [9, 11, 12]
        assert [(c["progress"], c.get("score_raw"), c.get("notes")) for c in al.saved_calls] == [
            (9, None, None),
            (11, None, None),
            (12, 85, "Great finale"),
        ]

        # 3. --no-sequential disables stepping and sends a single AniList save.
        al.saved_calls.clear()
        r3 = await engine.atomic_update(
            anilist_id=21, progress=15, status="CURRENT", sequential_progress=False
        )
        assert "anilist_progress_steps" not in r3
        assert [c["progress"] for c in al.saved_calls] == [15]

        # 4. +1 progress update makes a single AniList save (no redundant step).
        al.saved_calls.clear()
        r4 = await engine.atomic_update(anilist_id=21, progress=16, status="CURRENT")
        assert "anilist_progress_steps" not in r4
        assert [c["progress"] for c in al.saved_calls] == [16]

        # 5. private=True skips intermediate steps; PLANNING skips lookup & stepping.
        al.saved_calls.clear()
        _, priv_steps = await engine._save_anilist_sequential(
            21, status="CURRENT", progress=20, private=True, prev_progress=16, prev_status="CURRENT"
        )
        assert priv_steps == []
        assert [(c["progress"], c.get("private")) for c in al.saved_calls] == [(20, True)]

        al.saved_calls.clear()
        get_calls = 0
        orig_get = al.get_list_entry_for_media

        async def _counting_get(media_id: int) -> dict[str, Any] | None:
            nonlocal get_calls
            get_calls += 1
            return await orig_get(media_id)

        al.get_list_entry_for_media = _counting_get  # type: ignore[method-assign]
        r_plan = await engine.atomic_update(anilist_id=21, status="PLANNING", progress=5)
        assert "anilist_progress_steps" not in r_plan
        assert get_calls == 0
        assert [c["progress"] for c in al.saved_calls] == [5]

        # 6. sync dry-run previews planned progress_steps; live sync executes [5, 7].
        al.saved_calls.clear()
        preview = await engine.sync(dry_run=True, direction="a365_to_anilist")
        jump_act = next(a for a in preview["actions"] if a["anilist_id"] == 2002)
        assert jump_act["payload"]["progress_steps"] == [5, 7]
        assert not al.saved_calls

        applied = await engine.sync(dry_run=False, direction="a365_to_anilist")
        assert any(a["anilist_id"] == 2002 for a in applied["actions"])
        jump_calls = [c for c in al.saved_calls if c["media_id"] == 2002]
        assert [c["progress"] for c in jump_calls] == [5, 7]
    finally:
        await store.close()
