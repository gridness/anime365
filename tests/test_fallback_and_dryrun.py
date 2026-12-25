# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""Tests for smart embed height fallback, multipart stream guard, and dry-run mutations."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from anime365_cli.anime365_client import (
    EmbedTranslation,
    Episode,
    Series,
    StreamOption,
    Translation,
)
from anime365_cli.config import Settings
from anime365_cli.db import Store
from anime365_cli.runtime import AppContext
from anime365_cli.service import Anime365Service


def _ep(eid: int, num: str) -> Episode:
    return Episode(
        id=eid,
        seriesId=900,
        episodeFull=f"Ep {num}",
        episodeInt=num,
        episodeTitle="",
        episodeType="tv",
        firstUploadedDateTime="2026-01-01 00:00:00",
        isActive=1,
        isFirstUploaded=1,
    )


@pytest.mark.asyncio
async def test_play_auto_falls_back_past_fake_1080p_bd_embed(tmp_path: Path) -> None:
    class FakeHeightFallbackA365:
        has_token = True

        async def get_series_by_id(self, series_id: int, **_: Any) -> Series:
            return Series(id=series_id, isAiring=0, episodes=[_ep(9001, "5")])

        async def get_translations_for_episodes(
            self, episode_ids: list[int], **_: Any
        ) -> list[Translation]:
            return [
                Translation(
                    id=101,
                    seriesId=900,
                    episodeId=episode_ids[0],
                    type="raw",
                    qualityType="bd",
                    height=1080,  # Declared 1080p BD, but embed only serves 360p!
                    authorsSummary="FakeBD",
                    url="https://smotret-anime.app/watch/101",
                ),
                Translation(
                    id=102,
                    seriesId=900,
                    episodeId=episode_ids[0],
                    type="raw",
                    qualityType="tv",
                    height=1080,  # Real 1080p TV embed!
                    authorsSummary="RealTV",
                    url="https://smotret-anime.app/watch/102",
                ),
            ]

        async def get_translation_embed(self, translation_id: int) -> EmbedTranslation:
            if translation_id == 101:
                return EmbedTranslation(
                    embedUrl="https://smotret-anime.app/embed/101",
                    stream=[StreamOption(height=360, urls=["https://cdn.example/bd-360.mp4"])],
                )
            return EmbedTranslation(
                embedUrl="https://smotret-anime.app/embed/102",
                stream=[
                    StreamOption(height=1080, urls=["https://cdn.example/tv-1080.mp4"]),
                    StreamOption(height=720, urls=["https://cdn.example/tv-720.mp4"]),
                ],
            )

        def public_subtitle_url(self, tid: int, fmt: str = "ass") -> str:
            return f"https://smotret-anime.app/translations/{fmt}/{tid}"

    settings = Settings(data_dir=tmp_path, use_keyring=False, _anime365_token_override="tok")
    store = Store(settings.db_path)
    ctx = AppContext(settings=settings, store=store, a365=FakeHeightFallbackA365())  # type: ignore[arg-type]
    svc = Anime365Service(ctx)
    try:
        res = await svc.resolve_stream_or_play(
            series_id=900,
            episode_number=5,
            translation_type="raw",
            include_streams="best",
        )
        assert res["translation"]["translation_id"] == 102
        assert res["translation"]["quality_type"] == "tv"
        assert res["stream"]["streams"][0]["height"] == 1080
        assert res["playback"]["fallback_from"]["translation_id"] == 101
        assert res["playback"]["fallback_from"]["actual_max_height"] == 360
    finally:
        await ctx.aclose()


@pytest.mark.asyncio
async def test_stream_url_multipart_guard_and_dry_run_mutations(tmp_path: Path) -> None:
    class FakeMultipartA365:
        has_token = True
        writes = 0

        async def get_series_by_id(self, series_id: int, **_: Any) -> Series:
            return Series(id=series_id, isAiring=0, episodes=[_ep(9001, "1")])

        async def get_translations_for_episodes(
            self, episode_ids: list[int], **_: Any
        ) -> list[Translation]:
            return [
                Translation(
                    id=201,
                    seriesId=900,
                    episodeId=episode_ids[0],
                    type="raw",
                    qualityType="tv",
                    height=720,
                    authorsSummary="SplitCDN",
                    url="https://smotret-anime.app/watch/201",
                )
            ]

        async def get_translation_embed(self, translation_id: int) -> EmbedTranslation:
            return EmbedTranslation(
                embedUrl=f"https://smotret-anime.app/embed/{translation_id}",
                stream=[
                    StreamOption(
                        height=720,
                        urls=["https://cdn.example/part1.mp4", "https://cdn.example/part2.mp4"],
                    )
                ],
            )

        async def upsert_my_anime_list_entry(self, *_: Any, **__: Any) -> Any:
            self.writes += 1
            raise AssertionError("dry_run must not write to Anime365")

    class FakeNoWriteAL:
        has_token = True
        writes = 0

        async def save_list_entry(self, *_: Any, **__: Any) -> Any:
            self.writes += 1
            raise AssertionError("dry_run must not write to AniList")

    settings = Settings(
        data_dir=tmp_path,
        use_keyring=False,
        _anime365_token_override="tok",
        _anilist_token_override="tok",
    )
    store = Store(settings.db_path)
    await store.open()
    await store.upsert_series_batch(
        [{"series_id": 900, "anilist_id": 9000, "mal_id": 9000, "title_romaji": "TestShow"}]
    )
    await store.upsert_subtitle_doc(
        translation_id=555,
        series_id=900,
        anilist_id=9000,
        episode_id=9001,
        episode_int=1,
        lang="subJa",
        quality_type="tv",
        authors="Test",
        duration_ms=60_000,
        raw_path=None,
        lines=[{"start_ms": 5000, "end_ms": 8000, "style": "Default", "text": "テスト台詞"}],
    )

    fake_a365 = FakeMultipartA365()
    fake_al = FakeNoWriteAL()
    ctx = AppContext(
        settings=settings,
        store=store,
        a365=fake_a365,  # type: ignore[arg-type]
        anilist=fake_al,  # type: ignore[arg-type]
    )
    svc = Anime365Service(ctx)
    try:
        # Multipart stream rejected unless allow_multipart=True
        with pytest.raises(ValueError, match="multipart"):
            await svc.get_stream_url(series_id=900, episode_number=1)

        allowed = await svc.get_stream_url(series_id=900, episode_number=1, allow_multipart=True)
        assert allowed["multipart"] is True
        assert len(allowed["urls"]) == 2

        # atomic_update dry_run writes nothing
        upd = await svc.update_watch_progress(
            series_id=900, status="CURRENT", progress=3, dry_run=True
        )
        assert upd["dry_run"] is True
        assert fake_a365.writes == 0 and fake_al.writes == 0

        # mine_anki_card dry_run returns payload without calling AnkiConnect
        card = await svc.mine_anki_card(translation_id=555, line_index=0, dry_run=True)
        assert card["dry_run"] is True
        assert card["sentence"] == "テスト台詞"
        assert "anime365" in card["tags"]
    finally:
        await ctx.aclose()
