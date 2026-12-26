# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""Tests for per-episode studio preferences and progressive play fallback."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import anime365_cli.cli as cli_mod
from anime365_cli.anime365_client import (
    EmbedTranslation,
    Episode,
    Series,
    StreamOption,
    Translation,
)
from anime365_cli.config import Settings
from anime365_cli.db import (
    Store,
    normalize_studio_scope,
    parse_episode_spec,
)
from anime365_cli.runtime import AppContext
from anime365_cli.service import Anime365Service

runner = CliRunner()


def _ep(eid: int, num: int, series_id: int = 8814) -> Episode:
    return Episode(
        id=eid,
        seriesId=series_id,
        episodeFull=f"Ep {num}",
        episodeInt=str(num),
        episodeTitle="",
        episodeType="tv",
        firstUploadedDateTime="2026-01-01 00:00:00",
        isActive=1,
        isFirstUploaded=1,
    )


def test_episode_spec_parsing_and_scope_normalization() -> None:
    assert parse_episode_spec("7") == [(7, 7)]
    assert parse_episode_spec("8-10") == [(8, 10)]
    assert parse_episode_spec("12, 7, 11, 8-9") == [(7, 9), (11, 12)]

    assert normalize_studio_scope("global") == "global"
    assert normalize_studio_scope("a365:8814") == "a365:8814"
    assert normalize_studio_scope("a365:8814", episodes="8-10") == "a365:8814:ep:8-10"
    assert normalize_studio_scope("a365:8814:ep:12,11,7") == "a365:8814:ep:7,11-12"
    assert normalize_studio_scope("al:15451", episodes="1,2,3") == "al:15451:ep:1-3"

    for bad in ("", "0", "10-8", "1-2-3", "abc", "1,,2", "100001"):
        with pytest.raises(ValueError):
            parse_episode_spec(bad)

    with pytest.raises(ValueError):
        normalize_studio_scope("global", episodes="1-3")
    with pytest.raises(ValueError):
        normalize_studio_scope("a365:8814:ep:7", episodes="8")
    with pytest.raises(ValueError):
        normalize_studio_scope("a365:0")


@pytest.mark.asyncio
async def test_store_episode_studio_pref_precedence(tmp_path: Path) -> None:
    store = Store(tmp_path / "test.db")
    await store.open()
    try:
        await store.set_studio_pref("global", translation_type="subRu", quality_type="bd")
        await store.set_studio_pref(
            "a365:8814", translation_type="subRu", author_pattern="HSTeam", quality_type="bd"
        )
        await store.set_studio_pref(
            "a365:8814:ep:7-12",
            translation_type="subRu",
            author_pattern="WideGroup",
            quality_type="bd",
        )
        await store.set_studio_pref(
            "a365:8814:ep:8-10",
            translation_type="subRu",
            author_pattern="Firegorn Team",
            quality_type="bd",
        )
        await store.set_studio_pref(
            "a365:8814:ep:9",
            translation_type="subRu",
            author_pattern="ExactEp9",
            quality_type="bd",
        )

        # Single episode beats narrow range beats wide range beats series default
        p9 = await store.resolve_studio_pref(series_id=8814, episode_number=9)
        assert p9 is not None and p9["scope_key"] == "a365:8814:ep:9"

        p8 = await store.resolve_studio_pref(series_id=8814, episode_number=8)
        assert p8 is not None and p8["scope_key"] == "a365:8814:ep:8-10"

        p7 = await store.resolve_studio_pref(series_id=8814, episode_number=7)
        assert p7 is not None and p7["scope_key"] == "a365:8814:ep:7-12"

        p1 = await store.resolve_studio_pref(series_id=8814, episode_number=1)
        assert p1 is not None and p1["scope_key"] == "a365:8814"

        # al:<id>:ep:<spec> beats a365:<id>:ep:<spec>
        await store.set_studio_pref(
            "al:15451:ep:8-10",
            translation_type="subEn",
            author_pattern="FFF",
            quality_type="bd",
        )
        p8_al = await store.resolve_studio_pref(anilist_id=15451, series_id=8814, episode_number=8)
        assert p8_al is not None and p8_al["scope_key"] == "al:15451:ep:8-10"

        ep_rows = await store.list_episode_studio_prefs(anilist_id=15451, series_id=8814)
        assert {r["scope_key"] for r in ep_rows} == {
            "a365:8814:ep:7-12",
            "a365:8814:ep:8-10",
            "a365:8814:ep:9",
            "al:15451:ep:8-10",
        }
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_play_progressive_fallback_and_per_episode_prefs(tmp_path: Path) -> None:
    class FakeDxDA365:
        has_token = True

        async def get_series_by_id(self, series_id: int, **_: Any) -> Series:
            return Series(
                id=series_id,
                isAiring=0,
                episodes=[_ep(52041, 7), _ep(52042, 8), _ep(52045, 11)],
            )

        async def get_translations_for_episodes(
            self, episode_ids: list[int], **_: Any
        ) -> list[Translation]:
            eid = episode_ids[0]
            if eid == 52041:  # ep 7: both HSTeam BD and Firegorn BD
                return [
                    Translation(
                        id=4989779,
                        seriesId=8814,
                        episodeId=eid,
                        type="voiceRu",
                        qualityType="bd",
                        height=1080,
                        priority=100,
                        authorsSummary="MiraiDuB",
                        url="https://example.com/4989779",
                    ),
                    Translation(
                        id=4485589,
                        seriesId=8814,
                        episodeId=eid,
                        type="subRu",
                        qualityType="bd",
                        height=1080,
                        priority=50,
                        authorsSummary="Firegorn Team",
                        url="https://example.com/4485589",
                    ),
                    Translation(
                        id=3719483,
                        seriesId=8814,
                        episodeId=eid,
                        type="subRu",
                        qualityType="bd",
                        height=1080,
                        priority=40,
                        authorsSummary="HSTeam",
                        url="https://example.com/3719483",
                    ),
                ]
            if eid == 52042:  # ep 8: HSTeam is TV 720p only; Firegorn is BD 1080p; MiraiDuB is BD
                return [
                    Translation(
                        id=4991116,
                        seriesId=8814,
                        episodeId=eid,
                        type="voiceRu",
                        qualityType="bd",
                        height=1080,
                        priority=100,
                        authorsSummary="MiraiDuB",
                        url="https://example.com/4991116",
                    ),
                    Translation(
                        id=4485590,
                        seriesId=8814,
                        episodeId=eid,
                        type="subRu",
                        qualityType="bd",
                        height=1080,
                        priority=50,
                        authorsSummary="Firegorn Team",
                        url="https://example.com/4485590",
                    ),
                    Translation(
                        id=357091,
                        seriesId=8814,
                        episodeId=eid,
                        type="subRu",
                        qualityType="tv",
                        height=720,
                        priority=30,
                        authorsSummary="HSTeam",
                        url="https://example.com/357091",
                    ),
                ]
            # ep 11: HSTeam BD 1080p
            return [
                Translation(
                    id=4485573,
                    seriesId=8814,
                    episodeId=eid,
                    type="subRu",
                    qualityType="bd",
                    height=1080,
                    priority=50,
                    authorsSummary="Firegorn Team",
                    url="https://example.com/4485573",
                ),
                Translation(
                    id=3719487,
                    seriesId=8814,
                    episodeId=eid,
                    type="subRu",
                    qualityType="bd",
                    height=1080,
                    priority=40,
                    authorsSummary="HSTeam",
                    url="https://example.com/3719487",
                ),
            ]

        async def get_translation_embed(self, translation_id: int) -> EmbedTranslation:
            return EmbedTranslation(
                embedUrl=f"https://example.com/embed/{translation_id}",
                stream=[
                    StreamOption(
                        height=720 if translation_id == 357091 else 1080,
                        urls=[f"https://cdn.example/{translation_id}.mp4"],
                    )
                ],
            )

        def public_subtitle_url(self, tid: int, fmt: str = "ass") -> str:
            return f"https://example.com/{fmt}/{tid}"

    settings = Settings(data_dir=tmp_path, use_keyring=False, _anime365_token_override="tok")
    store = Store(settings.db_path)
    ctx = AppContext(settings=settings, store=store, a365=FakeDxDA365())  # type: ignore[arg-type]
    svc = Anime365Service(ctx)
    try:
        # 1. Bug regression: pref (subRu + HSTeam + bd) on ep 8 must NOT fall back to voiceRu!
        await svc.manage_studio_preferences(
            action="set",
            scope="a365:8814",
            translation_type="subRu",
            author_pattern="HSTeam",
            quality_type="bd",
        )
        ep8_fallback = await svc.resolve_stream_or_play(series_id=8814, episode_number=8)
        assert ep8_fallback["translation"]["type"] == "subRu"
        assert ep8_fallback["translation"]["translation_id"] == 357091  # HSTeam TV (kept author)
        assert ep8_fallback["playback"]["pref_fallback"]["dropped"] == ["quality"]

        # 2. Missing author on ep 8 drops author -> keeps subRu + bd -> picks Firegorn BD 1080p
        ep8_no_author = await svc.resolve_stream_or_play(
            series_id=8814,
            episode_number=8,
            translation_type="subRu",
            author_pattern="NonexistentStudio",
            quality_type="bd",
        )
        assert ep8_no_author["translation"]["type"] == "subRu"
        assert ep8_no_author["translation"]["translation_id"] == 4485590
        assert ep8_no_author["playback"]["pref_fallback"]["dropped"] == ["author"]

        # 3. Explicit --type that doesn't exist on episode must error, never switch to voiceRu
        with pytest.raises(ValueError, match="subJa"):
            await svc.resolve_stream_or_play(
                series_id=8814, episode_number=8, translation_type="subJa"
            )

        # 4. Add per-episode override for ep 8-10 -> exact matches across ep 7, 8, 11!
        await svc.manage_studio_preferences(
            action="set",
            scope="a365:8814",
            episodes="8-10",
            translation_type="subRu",
            author_pattern="Firegorn Team",
            quality_type="bd",
        )
        ep7 = await svc.resolve_stream_or_play(series_id=8814, episode_number=7)
        ep8 = await svc.resolve_stream_or_play(series_id=8814, episode_number=8)
        ep11 = await svc.resolve_stream_or_play(series_id=8814, episode_number=11)

        assert ep7["translation"]["translation_id"] == 3719483  # HSTeam BD
        assert ep7["playback"]["pref_scope"] == "a365:8814"
        assert "pref_fallback" not in ep7["playback"]

        assert ep8["translation"]["translation_id"] == 4485590  # Firegorn BD
        assert ep8["playback"]["pref_scope"] == "a365:8814:ep:8-10"
        assert "pref_fallback" not in ep8["playback"]

        assert ep11["translation"]["translation_id"] == 3719487  # HSTeam BD
        assert ep11["playback"]["pref_scope"] == "a365:8814"
        assert "pref_fallback" not in ep11["playback"]
    finally:
        await ctx.aclose()


def test_cli_episode_prefs_set_get_delete_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def make_ctx() -> AppContext:
        cfg = Settings(
            data_dir=tmp_path,
            use_keyring=False,
            _anime365_token_override="",
            _anilist_token_override="",
        )
        return AppContext(settings=cfg)

    monkeypatch.setattr(cli_mod, "_create_context", make_ctx)

    r_set = runner.invoke(
        cli_mod.app,
        [
            "prefs",
            "set",
            "a365:8814",
            "--episodes",
            "8-10",
            "--type",
            "subRu",
            "--author",
            "Firegorn Team",
            "--quality",
            "bd",
        ],
    )
    assert r_set.exit_code == 0, r_set.stderr
    saved = json.loads(r_set.stdout)["saved"]
    assert saved["scope_key"] == "a365:8814:ep:8-10"
    assert saved["author_pattern"] == "Firegorn Team"

    # Querying single episode 9 resolves the 8-10 range override cleanly
    r_get = runner.invoke(cli_mod.app, ["prefs", "get", "a365:8814", "--ep", "9"])
    assert r_get.exit_code == 0, r_get.stderr
    got = json.loads(r_get.stdout)
    assert got["scope"] == "a365:8814:ep:9"
    assert got["preference"] is None
    assert got["resolved"]["scope_key"] == "a365:8814:ep:8-10"

    # Deleting via non-canonical equivalent spec "10,8,9" deletes "a365:8814:ep:8-10"
    r_del = runner.invoke(cli_mod.app, ["prefs", "delete", "a365:8814", "--ep", "10,8,9"])
    assert r_del.exit_code == 0, r_del.stderr
    assert json.loads(r_del.stdout) == {"scope": "a365:8814:ep:8-10", "deleted": True}

    # Invalid range -> exit code 2
    r_bad = runner.invoke(
        cli_mod.app, ["prefs", "set", "a365:8814", "--episodes", "10-8", "--type", "subRu"]
    )
    assert r_bad.exit_code == 2
    assert json.loads(r_bad.stderr)["error"]["code"] == "validation_error"


@pytest.mark.asyncio
async def test_pref_min_height_used_for_embed_fallback(tmp_path: Path) -> None:
    class FakeMinHeightA365:
        has_token = True

        async def get_series_by_id(self, series_id: int, **_: Any) -> Series:
            return Series(id=series_id, isAiring=0, episodes=[_ep(9001, 1, series_id=series_id)])

        async def get_translations_for_episodes(
            self, episode_ids: list[int], **_: Any
        ) -> list[Translation]:
            return [
                Translation(
                    id=1,
                    seriesId=900,
                    episodeId=episode_ids[0],
                    type="subRu",
                    qualityType="bd",
                    height=1080,
                    priority=100,
                    authorsSummary="GroupA",
                    url="https://example.com/1",
                ),
                Translation(
                    id=2,
                    seriesId=900,
                    episodeId=episode_ids[0],
                    type="subRu",
                    qualityType="bd",
                    height=1080,
                    priority=50,
                    authorsSummary="GroupB",
                    url="https://example.com/2",
                ),
            ]

        async def get_translation_embed(self, translation_id: int) -> EmbedTranslation:
            if translation_id == 1:
                return EmbedTranslation(
                    embedUrl="https://example.com/e/1",
                    stream=[StreamOption(height=720, urls=["https://cdn.example/720.mp4"])],
                )
            return EmbedTranslation(
                embedUrl="https://example.com/e/2",
                stream=[StreamOption(height=1080, urls=["https://cdn.example/1080.mp4"])],
            )

        def public_subtitle_url(self, tid: int, fmt: str = "ass") -> str:
            return f"https://example.com/{fmt}/{tid}"

    settings = Settings(data_dir=tmp_path, use_keyring=False, _anime365_token_override="tok")
    store = Store(settings.db_path)
    ctx = AppContext(settings=settings, store=store, a365=FakeMinHeightA365())  # type: ignore[arg-type]
    svc = Anime365Service(ctx)
    try:
        await svc.manage_studio_preferences(
            action="set",
            scope="a365:900",
            translation_type="subRu",
            quality_type="bd",
            min_height=1080,
        )
        res = await svc.resolve_stream_or_play(
            series_id=900, episode_number=1, include_streams="best"
        )
        # Embed 1 only has 720p < pref.min_height=1080 -> auto-falls back to embed 2 (1080p)
        assert res["translation"]["translation_id"] == 2
        assert res["playback"]["fallback_from"]["translation_id"] == 1
        assert res["playback"]["fallback_from"]["actual_max_height"] == 720
    finally:
        await ctx.aclose()
