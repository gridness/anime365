# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""Regression tests for PHP payload quirks, 1000-row pagination, author matching, and CLI bugs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from pydantic import ValidationError as PydanticValidationError
from typer.testing import CliRunner

import anime365_cli.cli as cli_mod
from anime365_cli.anime365_client import (
    Anime365Client,
    EmbedTranslation,
    Episode,
    Series,
    StreamOption,
    Translation,
    author_matches_text,
)
from anime365_cli.config import Settings
from anime365_cli.db import SchemaVersionError, Store, search_quotes_sync, select_studio_pref
from anime365_cli.runtime import AppContext
from anime365_cli.service import EXIT_ERROR, Anime365Service, classify_error
from anime365_cli.subtitles import SubtitleEngine, parse_timestamp_to_ms
from anime365_cli.watchability import MATRIX_CACHE_VERSION, _select_ranked_translations

runner = CliRunner()


def test_php_sparse_array_dicts_and_empty_objects_parse_cleanly() -> None:
    tr = Translation.model_validate(
        {
            "id": 999,
            "authorsList": {"0": "Anfei", "10": "Last", "2": "RichDub", "3": "Nall"},
            "authorsSummary": "Anfei & RichDub & Nall & Last",
            "episode": [],
            "series": [],
        }
    )
    assert tr.authors_list == ["Anfei", "RichDub", "Nall", "Last"]
    assert tr.episode is None
    assert tr.series is None

    series = Series.model_validate(
        {
            "id": 8762,
            "titles": [],
            "episodes": {
                "0": {"id": 101, "episodeInt": "1"},
                "2": {"id": 103, "episodeInt": "3"},
            },
        }
    )
    assert series.titles is None
    assert series.episodes is not None
    assert [e.id for e in series.episodes] == [101, 103]

    embed = EmbedTranslation.model_validate(
        {
            "embedUrl": "https://example.com/e/1",
            "stream": {
                "0": {"height": 1080, "urls": {"0": "https://cdn/1.mp4", "2": "https://cdn/2.mp4"}}
            },
            "download": {"1": {"height": 720, "url": "https://cdn/dl.mp4"}},
        }
    )
    assert len(embed.stream) == 1
    assert embed.stream[0].urls == ["https://cdn/1.mp4", "https://cdn/2.mp4"]
    assert len(embed.download) == 1
    assert embed.download[0].height == 720


@pytest.mark.asyncio
@respx.mock
async def test_get_translations_for_episodes_paginates_past_1000_and_filters(
    tmp_path: Path,
) -> None:
    settings = Settings(
        data_dir=tmp_path,
        anime365_mirrors=("https://smotret-anime.app/api",),
        use_keyring=False,
        _anime365_token_override="",
    )

    def _responder(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params.get("offset") or "0")
        assert request.url.params.get("type") == "subRu"
        assert request.url.params.get("qualityType") == "bd"
        if offset == 0:
            rows = [
                {
                    "id": i + 1,
                    "seriesId": 30071,
                    "episodeId": 101,
                    "type": "subRu",
                    "qualityType": "bd",
                    "height": 1080,
                    "authorsList": {"0": "StudioA", "2": "StudioB"} if i == 0 else ["StudioA"],
                }
                for i in range(1000)
            ]
            return httpx.Response(200, json={"data": rows})
        # Include 1 overlapping id (1000) + 150 new ids to verify deduplication.
        rows = [
            {
                "id": 1000 + i,
                "seriesId": 30071,
                "episodeId": 101,
                "type": "subRu",
                "qualityType": "bd",
                "height": 1080,
                "authorsList": ["StudioA"],
            }
            for i in range(151)
        ]
        return httpx.Response(200, json={"data": rows})

    route = respx.get("https://smotret-anime.app/api/translations").mock(side_effect=_responder)
    client = Anime365Client(settings)
    try:
        res = await client.get_translations_for_episodes(
            [101], translation_type="subRu", quality_type="bd"
        )
        assert len(route.calls) == 2
        assert len(res) == 1150
        assert res[0].authors_list == ["StudioA", "StudioB"]
    finally:
        await client.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_fetch_catalog_page_handles_empty_list_titles(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path,
        anime365_mirrors=("https://smotret-anime.app/api",),
        use_keyring=False,
        _anime365_token_override="",
    )
    respx.get("https://smotret-anime.app/api/series").mock(
        return_value=httpx.Response(
            200,
            json={"data": [{"id": 10, "titles": [], "type": "tv", "isActive": 1}]},
        )
    )
    client = Anime365Client(settings)
    try:
        rows = await client.fetch_catalog_page(after_id=0)
        assert len(rows) == 1
        assert rows[0]["series_id"] == 10
        assert rows[0]["title_romaji"] is None
    finally:
        await client.aclose()


def test_author_matching_rejects_reverse_substring_and_ranks_exact_first() -> None:
    # Must NOT match shorter candidate against longer pattern
    assert not author_matches_text("SovetRomantica", None, "SovetRomantica & YakuSub Studio")
    assert not author_matches_text("shojosei", None, "Shojosei & Xellos Slayer")
    assert not author_matches_text("ru", None, "one-piece_ru")
    assert not author_matches_text("Ani", None, "Wakanim")
    assert not author_matches_text("Fire", None, "Firegorn Team")

    # Must STILL match valid substrings and close lookalikes (e.g. Cyrillic 'а')
    assert author_matches_text("Lurid & Stan WarHammer", None, "Lurid")
    assert author_matches_text("Ziggy Team (Angara)", None, "Ziggy Team")
    assert author_matches_text(
        "SovetRomantic\u0430 (Angara & BadNewsZiggy)", None, "SovetRomantica"
    )

    # Exact substring must beat fuzzy match even when fuzzy has higher priority
    fuzzy_tr = Translation(
        id=1,
        type="subRu",
        qualityType="bd",
        height=1080,
        priority=999,
        authorsSummary="SovetRomantic\u0430",
    )
    exact_tr = Translation(
        id=2,
        type="subRu",
        qualityType="bd",
        height=1080,
        priority=10,
        authorsSummary="SovetRomantica",
    )
    ranked, dropped = _select_ranked_translations(
        [fuzzy_tr, exact_tr],
        use_type="subRu",
        use_author="SovetRomantica",
        use_qual="bd",
    )
    assert dropped == []
    assert [t.id for t in ranked] == [2, 1]


def test_select_studio_pref_prefers_tighter_matching_interval_over_total_span() -> None:
    prefs = [
        {"scope_key": "a365:8762", "author_pattern": "one-piece_ru", "updated_at": 10},
        {"scope_key": "a365:8762:ep:100-105", "author_pattern": "ArcGroup", "updated_at": 20},
        {
            "scope_key": "a365:8762:ep:6,12,24-25,28,53,68,93,103,110",
            "author_pattern": "GapFix",
            "updated_at": 30,
        },
    ]
    # On ep 103, single-episode gap interval (103,103) width=1 beats range (100,105) width=6
    hit = select_studio_pref(prefs, series_id=8762, episode_number=103)
    assert hit is not None and hit["author_pattern"] == "GapFix"
    # On ep 104, range (100,105) matches
    hit104 = select_studio_pref(prefs, series_id=8762, episode_number=104)
    assert hit104 is not None and hit104["author_pattern"] == "ArcGroup"


def test_classify_error_separates_pydantic_and_schema_errors() -> None:
    with pytest.raises(PydanticValidationError) as exc_info:
        Translation.model_validate({"id": "not-an-int"})
    err = classify_error(exc_info.value)
    assert err.code == "api_parse_error"
    assert err.exit_code == EXIT_ERROR

    ver_err = classify_error(SchemaVersionError("newer db"))
    assert ver_err.code == "schema_version_error"
    assert ver_err.exit_code == EXIT_ERROR


@pytest.mark.asyncio
async def test_ensure_indexed_with_signs_does_not_pollute_fts(tmp_path: Path) -> None:
    ass_sample = (
        "[Script Info]\nScriptType: v4.00+\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,"
        "0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n"
        "Style: Signs,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,"
        "0,0,0,0,100,100,0,0,1,2,2,8,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:01.00,0:00:03.00,Signs,,0,0,0,,SIGN_TEXT_ONLY\n"
        "Dialogue: 0,0:00:04.00,0:00:06.00,Default,,0,0,0,,Clean spoken dialogue\n"
    )

    class FakeA365:
        async def fetch_subtitle_text(self, tid: int, *, fmt: str = "ass") -> tuple[str, str]:
            return ass_sample, f"https://example.com/{tid}.{fmt}"

    settings = Settings(data_dir=tmp_path, use_keyring=False)
    store = Store(settings.db_path)
    await store.open()
    try:
        engine = SubtitleEngine(settings, store, FakeA365())  # type: ignore[arg-type]
        tr = Translation(id=4242, seriesId=10, episodeId=100, type="subRu", qualityType="bd")

        # First fetch WITH include_signs=True
        _, signed = await engine.ensure_indexed(tr, include_signs=True)
        assert [row["text"] for row in signed] == ["SIGN_TEXT_ONLY", "Clean spoken dialogue"]

        # FTS5 and subsequent dialogue-only fetch must stay clean (no SIGN_TEXT_ONLY)
        _, clean = await engine.ensure_indexed(tr, include_signs=False)
        assert [row["text"] for row in clean] == ["Clean spoken dialogue"]
        fts_sign = await store.search_subtitle_fts("SIGN_TEXT_ONLY")
        assert fts_sign["total"] == 0
        fts_clean = await store.search_subtitle_fts("spoken")
        assert fts_clean["total"] == 1
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_matrix_cache_version_invalidates_stale_unversioned_entry(tmp_path: Path) -> None:
    calls = 0

    class FakeA365:
        has_token = False

        async def get_series_by_id(self, series_id: int, **_: Any) -> Series:
            return Series(
                id=series_id,
                isAiring=0,
                episodes=[Episode(id=101, episodeInt="1", episodeType="tv", isActive=1)],
            )

        async def get_translations_for_episodes(
            self, ep_ids: list[int], **_: Any
        ) -> list[Translation]:
            nonlocal calls
            calls += 1
            return [
                Translation(
                    id=555,
                    seriesId=30071,
                    episodeId=ep_ids[0],
                    type="subRu",
                    qualityType="bd",
                    height=1080,
                    authorsSummary="AniLibria",
                )
            ]

    settings = Settings(data_dir=tmp_path, use_keyring=False)
    store = Store(settings.db_path)
    await store.open()
    try:
        # Seed legacy cache entry lacking matrix_version
        await store.set_translation_cache(
            30071,
            {"series_id": 30071, "is_airing": False, "has_bd": True, "checked_at": 9999999999},
            is_airing=False,
        )
        ctx = AppContext(settings=settings, store=store, a365=FakeA365())  # type: ignore[arg-type]
        matrix = await ctx.watchability.get_series_release_matrix(30071)
        assert calls == 1
        assert matrix["matrix_version"] == MATRIX_CACHE_VERSION
        # Second call hits cache
        await ctx.watchability.get_series_release_matrix(30071)
        assert calls == 1
    finally:
        await store.close()


def test_cli_standalone_tid_play_stream_url_and_show_full_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeA365:
        has_token = True

        async def get_translation_by_id(self, translation_id: int, **_: Any) -> Translation:
            return Translation(
                id=translation_id,
                seriesId=30071,
                episodeId=304698,
                type="subRu",
                qualityType="bd",
                height=1080,
                authorsSummary="AniLibria",
                url=f"https://example.com/t/{translation_id}",
                episode=Episode(id=304698, episodeInt="1", episodeType="tv", isActive=1),
            )

        async def get_translation_embed(self, translation_id: int) -> EmbedTranslation:
            return EmbedTranslation(
                embedUrl=f"https://example.com/e/{translation_id}",
                stream=[StreamOption(height=1080, urls=["https://cdn.example/1080.mp4"])],
            )

        async def get_series_by_id(self, series_id: int, **_: Any) -> Series:
            return Series(
                id=series_id,
                isAiring=0,
                episodes=[Episode(id=304698, episodeInt="1", episodeType="tv", isActive=1)],
            )

        async def get_translations_for_episodes(
            self, ep_ids: list[int], **_: Any
        ) -> list[Translation]:
            return [
                Translation(
                    id=5585919,
                    seriesId=30071,
                    episodeId=ep_ids[0],
                    type="subRu",
                    qualityType="bd",
                    height=1080,
                    authorsSummary="AniLibria",
                )
            ]

        def public_subtitle_url(self, tid: int, fmt: str = "ass") -> str:
            return f"https://example.com/{fmt}/{tid}"

        async def aclose(self) -> None:
            return

    def make_ctx() -> AppContext:
        cfg = Settings(
            data_dir=tmp_path,
            use_keyring=False,
            _anime365_token_override="tok",
            _anilist_token_override="",
        )
        return AppContext(settings=cfg, a365=FakeA365())  # type: ignore[arg-type]

    monkeypatch.setattr(cli_mod, "_create_context", make_ctx)

    r_play = runner.invoke(cli_mod.app, ["play", "--tid", "5585919"])
    assert r_play.exit_code == 0, r_play.stderr
    d_play = json.loads(r_play.stdout)
    assert d_play["series_id"] == 30071
    assert d_play["episode_number"] == 1
    assert d_play["translation"]["translation_id"] == 5585919

    r_url = runner.invoke(cli_mod.app, ["stream-url", "--tid", "5585919", "--json"])
    assert r_url.exit_code == 0, r_url.stderr
    assert json.loads(r_url.stdout)["url"] == "https://cdn.example/1080.mp4"

    # --full-scan implies --coverage cleanly; --ep + --full-scan is rejected with exit 2
    r_fs = runner.invoke(cli_mod.app, ["show", "--a365", "30071", "--full-scan", "--type", "subRu"])
    assert r_fs.exit_code == 0, r_fs.stderr
    assert json.loads(r_fs.stdout)["sampled"] is False

    r_bad = runner.invoke(cli_mod.app, ["show", "--a365", "30071", "--ep", "1", "--full-scan"])
    assert r_bad.exit_code == 2


@pytest.mark.asyncio
async def test_negative_timestamp_rejected_and_hash_path_quotes_search(tmp_path: Path) -> None:
    for bad in ("-5", "-01:00", "01:-10"):
        with pytest.raises(ValueError):
            parse_timestamp_to_ms(bad)

    special_dir = tmp_path / "dir#1"
    db_path = special_dir / "state.db"
    store = Store(db_path)
    await store.open()
    try:
        await store.upsert_subtitle_doc(
            translation_id=1,
            series_id=10,
            anilist_id=None,
            episode_id=100,
            episode_int=1,
            lang="subEn",
            quality_type="bd",
            authors="Test",
            duration_ms=5000,
            raw_path=None,
            lines=[{"start_ms": 0, "end_ms": 1000, "style": "Default", "text": "special path hit"}],
        )
    finally:
        await store.close()

    res = search_quotes_sync(db_path, "special")
    assert res["total"] == 1
    _ = Anime365Service  # keep module import coverage explicit
