# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""Tests for SQLite WAL/FTS5 store, subtitle parsing, dual pairing, and JWT inspection."""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from typing import Any, cast

import pytest

from anime365_cli.config import inspect_jwt_expiry
from anime365_cli.db import Store
from anime365_cli.subtitles import (
    SubtitleEngine,
    format_ms,
    pair_dual_lines,
    parse_and_clean_subtitles,
    parse_timestamp_to_ms,
    tokenize_text,
)

SAMPLE_ASS = (  # noqa: E501
    "[Script Info]\n"
    "ScriptType: v4.00+\n\n"
    "[V4+ Styles]\n"
    "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
    "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
    "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
    "Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,"
    "0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n"
    "Style: OP_Karaoke,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,"
    "0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n"
    "Style: Sign_Top,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,"
    "0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
    "[Events]\n"
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    "Dialogue: 0,0:00:01.00,0:00:03.00,OP_Karaoke,,0,0,0,,Opening song lyrics\n"
    "Dialogue: 0,0:00:04.00,0:00:06.00,Sign_Top,,0,0,0,,Chapter 1\n"
    "Dialogue: 0,0:00:05.00,0:00:06.00,Default,,0,0,0,,{\\p1}m 0 0 l 100 0 100 100{\\p0}\n"
    "Dialogue: 0,0:00:10.00,0:00:12.00,Default,,0,0,0,,{\\i1}魔法使いの旅が始まる{\\i0}\n"
    "Dialogue: 0,0:00:12.10,0:00:13.00,Default,,0,0,0,,魔法使いの旅が始まる\n"
    "Dialogue: 0,0:00:15.00,0:00:18.00,Default,,0,0,0,,人間を知るための旅だ\\N忘れないで\n"
)


def test_parse_and_clean_subtitles_strips_signs_drawings_and_dupes() -> None:
    lines, max_end = parse_and_clean_subtitles(SAMPLE_ASS, include_signs=False)
    assert len(lines) == 2
    assert lines[0]["text"] == "魔法使いの旅が始まる"
    # Deduplicated adjacent frame extended end_ms from 12000 to 13000.
    assert lines[0]["start_ms"] == 10_000
    assert lines[0]["end_ms"] == 13_000
    assert lines[1]["text"] == "人間を知るための旅だ 忘れないで"
    assert max_end == 18_000


def test_parse_and_clean_subtitles_include_signs() -> None:
    lines, _ = parse_and_clean_subtitles(SAMPLE_ASS, include_signs=True)
    texts = [line["text"] for line in lines]
    assert "Opening song lyrics" in texts
    assert "Chapter 1" in texts
    # Vector drawing is ALWAYS stripped.
    assert not any("m 0 0" in t for t in texts)


def test_pair_dual_lines_aligns_overlapping_dialogue() -> None:
    primary = [
        {"line_index": 0, "start_ms": 10_000, "end_ms": 13_000, "text": "魔法使いの旅が始まる"},
        {"line_index": 1, "start_ms": 25_000, "end_ms": 27_000, "text": "さようなら"},
    ]
    secondary = [
        {
            "line_index": 0,
            "start_ms": 10_200,
            "end_ms": 12_900,
            "text": "Путешествие мага начинается",
        },
        {"line_index": 1, "start_ms": 40_000, "end_ms": 42_000, "text": "Не совпадает"},
    ]
    paired = pair_dual_lines(primary, secondary)
    assert paired[0]["secondary_text"] == "Путешествие мага начинается"
    assert paired[0]["timestamp"] == "00:10"
    assert paired[1]["secondary_text"] is None


def test_timestamp_helpers_and_jwt_inspector() -> None:
    assert parse_timestamp_to_ms("14:22") == 862_000
    assert parse_timestamp_to_ms("01:02:03.5") == 3_723_500
    assert parse_timestamp_to_ms("00:00.29") == 290
    assert parse_timestamp_to_ms("06:56.3") == 416_300
    assert format_ms(862_000) == "14:22"
    assert format_ms(3_723_500) == "01:02:03"
    assert format_ms(415_950, subsecond=True) == "06:56.0"
    assert format_ms(416_300, subsecond=True) == "06:56.3"
    assert format_ms(416_500, subsecond=True) == "06:56.5"
    assert format_ms(3_723_500, subsecond=True) == "01:02:03.5"
    assert format_ms(416_000, subsecond="auto") == "06:56"
    assert format_ms(416_040, subsecond="auto") == "06:56"
    assert format_ms(416_300, subsecond="auto") == "06:56.3"
    assert format_ms(416_250, subsecond="auto") == "06:56.3"
    for bad in ("nan", "inf", "-1", "01:nan", "not found", "01:bad"):
        with pytest.raises(ValueError):
            parse_timestamp_to_ms(bad)

    exp = int(time.time()) + 5 * 86400
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    token = f"eyJhbGciOiJSUzI1NiJ9.{payload}.sig"
    info = inspect_jwt_expiry(token)
    assert info["present"] is True
    assert info["expired"] is False
    assert info["expiring_soon"] is True


def test_tokenize_and_difficulty_scoring() -> None:
    ja_tokens = tokenize_text("魔法使いの冒険とカタカナの旅", "subJa")
    assert "魔法使いの" in ja_tokens or any("魔法使い" in t for t in ja_tokens)
    assert "カタカナ" in ja_tokens

    en_tokens = tokenize_text("The wizard journeyed across ancient mountains", "subEn")
    assert "wizard" in en_tokens
    assert "the" not in en_tokens

    engine = SubtitleEngine.__new__(SubtitleEngine)
    lines = [
        {"start_ms": 0, "end_ms": 3000, "text": "The wizard journeyed across ancient mountains"},
        {"start_ms": 4000, "end_ms": 7000, "text": "Ancient mountains hold hidden magic"},
    ]
    metrics = engine.score_lines_difficulty(
        lines,
        lang="subEn",
        duration_ms=60_000,
        known_words={"wizard", "ancient", "mountains", "magic"},
    )
    assert metrics["total_tokens"] > 0
    assert metrics["known_coverage_pct"] is not None
    assert metrics["known_coverage_pct"] > 50.0


@pytest.mark.asyncio
async def test_store_fts5_and_studio_prefs(tmp_path: Path) -> None:
    store = Store(tmp_path / "test.db")
    await store.open()
    try:
        await store.upsert_series_batch(
            [
                {
                    "series_id": 30414,
                    "anilist_id": 154587,
                    "mal_id": 52991,
                    "title_romaji": "Sousou no Frieren",
                    "title_ru": "Провожающая в последний путь Фрирен",
                    "title_en": "Frieren: Beyond Journey's End",
                    "series_type": "tv",
                    "episodes_count": 28,
                    "is_airing": 0,
                    "is_active": 1,
                    "year": 2023,
                    "season": "autumn",
                    "url": "https://smotret-anime.org/catalog/frieren-30414",
                }
            ]
        )

        await store.upsert_subtitle_doc(
            translation_id=999001,
            series_id=30414,
            anilist_id=154587,
            episode_id=291395,
            episode_int=1,
            lang="subRu",
            quality_type="bd",
            authors="YakuSub Studio",
            duration_ms=1_440_000,
            raw_path=None,
            lines=[
                {
                    "start_ms": 12_000,
                    "end_ms": 15_000,
                    "style": "Default",
                    "text": "Десять лет пролетели как мгновение",
                },
                {
                    "start_ms": 20_000,
                    "end_ms": 24_000,
                    "style": "Default",
                    "text": "Пора отправляться на север",
                },
            ],
        )

        res = await store.search_subtitle_fts("мгновение", lang="subRu", anilist_ids=[154587])
        assert res["total"] == 1
        assert res["matches"][0]["series_id"] == 30414
        assert res["matches"][0]["episode_int"] == 1

        # Studio preferences fallback chain: al:<id> -> a365:<id> -> global
        await store.set_studio_pref("global", translation_type="subRu", quality_type="bd")
        pref = await store.resolve_studio_pref(anilist_id=154587, series_id=30414)
        assert pref is not None and pref["scope_key"] == "global"

        await store.set_studio_pref(
            "al:154587", translation_type="voiceRu", author_pattern="StudioBand"
        )
        pref2 = await store.resolve_studio_pref(anilist_id=154587, series_id=30414)
        assert pref2 is not None and pref2["scope_key"] == "al:154587"
        assert pref2["author_pattern"] == "StudioBand"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_ensure_first_available_skips_hardsub_404(tmp_path: Path) -> None:
    from anime365.errors import Anime365Error

    from anime365_cli.anime365_client import Translation
    from anime365_cli.config import Settings

    class FakeA365Subs:
        async def fetch_subtitle_text(self, tid: int, *, fmt: str = "ass") -> tuple[str, str]:
            if tid == 1:
                raise Anime365Error(404, "hardsub only")
            return SAMPLE_ASS, f"https://smotret-anime.org/translations/{fmt}/{tid}"

    settings = Settings(data_dir=tmp_path, use_keyring=False)
    store = Store(settings.db_path)
    await store.open()
    try:
        engine = SubtitleEngine(settings, store, cast(Any, FakeA365Subs()))
        trs = [
            Translation(
                id=1, seriesId=10, episodeId=100, type="subJa", qualityType="bd", height=1080
            ),
            Translation(
                id=2, seriesId=10, episodeId=100, type="subJa", qualityType="tv", height=1080
            ),
        ]
        ranked = engine.rank_subtitle_translations(trs, lang_type="subJa")
        assert [t.id for t in ranked] == [1, 2]
        hit = await engine.ensure_first_available(ranked, anilist_id=999, episode_int=1)
        assert hit is not None
        picked, doc, lines = hit
        assert picked.id == 2
        assert doc["line_count"] == 2
        assert doc["quality_type"] == "tv"
        assert doc["raw_path"] is not None
        assert Path(doc["raw_path"]).is_file()
        assert len(lines) == 2

        # Deleting the raw file on disk + require_raw_file=True transparently re-downloads it.
        raw_file = Path(doc["raw_path"])
        raw_file.unlink()
        assert not raw_file.exists()
        doc_refreshed, _ = await engine.ensure_indexed(picked, require_raw_file=True)
        assert doc_refreshed["raw_path"] == str(raw_file)
        assert raw_file.is_file()

        # Re-querying cached translation with include_signs=True returns sign lines from raw file
        # without clobbering the dialogue-only FTS5 index.
        _, signed_lines = await engine.ensure_indexed(picked, include_signs=True)
        signed_texts = [line["text"] for line in signed_lines]
        assert "Opening song lyrics" in signed_texts
        assert "Chapter 1" in signed_texts
        cached_clean = await store.get_all_subtitle_lines(picked.id)
        assert len(cached_clean) == 2
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_replace_fribb_map_handles_live_dict_and_list_schema(tmp_path: Path) -> None:
    store = Store(tmp_path / "fribb.db")
    await store.open()
    try:
        rows = [
            {
                "anilist_id": 290,
                "mal_id": 290,
                "anidb_id": 1,
                "tvdb_id": 72025,
                "themoviedb_id": {"tv": 26209},
                "kitsu_id": 265,
                "imdb_id": ["tt0286390", "tt9999999"],
            },
            {
                "anilist_id": 154587,
                "mal_id": 52991,
                "thetvdb_id": "424536",
                "themoviedb_id": {"movie": [62913, 62914]},
                "imdb_id": [],
            },
            {
                "anilist_id": 1,
                "mal_id": 1,
                "tmdb_id": 30991,
                "imdb_id": "tt0213338",
            },
            {"type": "TV"},  # no IDs -> skipped
        ]
        inserted = await store.replace_fribb_map(rows)
        assert inserted == 3

        r1 = await store.lookup_fribb_by_anilist(290)
        assert r1 is not None
        assert r1["tmdb_id"] == 26209
        assert r1["tvdb_id"] == 72025
        assert r1["imdb_id"] == "tt0286390"

        r2 = await store.lookup_fribb_by_anilist(154587)
        assert r2 is not None
        assert r2["tmdb_id"] == 62913
        assert r2["tvdb_id"] == 424536
        assert r2["imdb_id"] is None

        bulk = await store.lookup_fribb_bulk_by_mal([290, 52991, 999999])
        assert set(bulk.keys()) == {290, 52991}
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_search_subtitle_fts_handles_punctuation_and_invalid_syntax(tmp_path: Path) -> None:
    store = Store(tmp_path / "fts.db")
    await store.open()
    try:
        await store.upsert_subtitle_doc(
            translation_id=500,
            series_id=30414,
            anilist_id=154587,
            episode_id=1,
            episode_int=1,
            lang="subEn",
            quality_type="bd",
            authors="Test",
            duration_ms=60_000,
            raw_path=None,
            lines=[
                {
                    "start_ms": 1000,
                    "end_ms": 3000,
                    "style": "Default",
                    "text": "Don't give up! hello:world anti-hero",
                }
            ],
        )

        # Punctuation / colon / apostrophe / unbalanced quote / bare operator must not raise.
        res1 = await store.search_subtitle_fts("don't give up")
        assert res1["total"] == 1
        res2 = await store.search_subtitle_fts("hello:world")
        assert res2["total"] == 1
        res3 = await store.search_subtitle_fts("anti-hero")
        assert res3["total"] == 1
        res4 = await store.search_subtitle_fts('"""unbalanced')
        assert res4["total"] == 0
        res5 = await store.search_subtitle_fts("   ")
        assert res5["total"] == 0
        res6 = await store.search_subtitle_fts("OR")
        assert res6["total"] == 0
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_compact_subtitles_index_all_translations_and_compact_quotes(tmp_path: Path) -> None:
    from typing import Any

    from anime365_cli.anime365_client import Episode, Series, Translation
    from anime365_cli.config import Settings
    from anime365_cli.db import search_quotes_sync
    from anime365_cli.runtime import AppContext
    from anime365_cli.service import Anime365Service

    ass_ac = (
        "[Script Info]\nScriptType: v4.00+\n[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:12:19.00,0:12:22.00,Default,,0,0,0,,Okay, I'm all pumped up!\n"
    )
    ass_cr = (
        "[Script Info]\nScriptType: v4.00+\n[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:12:19.00,0:12:22.00,Default,,0,0,0,,All right! I'm all fired up!\n"
    )
    ass_ru = (
        "[Script Info]\nScriptType: v4.00+\n[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:12:19.20,0:12:22.00,Default,,0,0,0,,Отлично, я аж воспылал!\n"
    )

    class FakeMultiSubA365:
        has_token = False

        async def get_series_by_id(self, series_id: int, **_: Any) -> Series:
            return Series(
                id=series_id,
                isAiring=0,
                episodes=[
                    Episode(
                        id=4128,
                        seriesId=series_id,
                        episodeFull="Ep 1",
                        episodeInt="1",
                        episodeTitle="",
                        episodeType="tv",
                        firstUploadedDateTime="2026-01-01 00:00:00",
                        isActive=1,
                        isFirstUploaded=1,
                    ),
                    Episode(
                        id=4130,
                        seriesId=series_id,
                        episodeFull="Ep 3",
                        episodeInt="3",
                        episodeTitle="",
                        episodeType="tv",
                        firstUploadedDateTime="2026-01-01 00:00:00",
                        isActive=1,
                        isFirstUploaded=1,
                    ),
                ],
            )

        async def get_translations_for_episodes(
            self, episode_ids: list[int], **_: Any
        ) -> list[Translation]:
            out: list[Translation] = []
            for eid in episode_ids:
                out.extend(
                    [
                        Translation(
                            id=eid * 10 + 1,
                            seriesId=571,
                            episodeId=eid,
                            type="subEn",
                            qualityType="bd",
                            height=1080,
                            authorsSummary="A&C",
                        ),
                        Translation(
                            id=eid * 10 + 2,
                            seriesId=571,
                            episodeId=eid,
                            type="subEn",
                            qualityType="tv",
                            height=720,
                            authorsSummary="Crunchyroll",
                        ),
                        Translation(
                            id=eid * 10 + 3,
                            seriesId=571,
                            episodeId=eid,
                            type="subRu",
                            qualityType="tv",
                            height=720,
                            authorsSummary="RuTeam",
                        ),
                    ]
                )
            return out

        async def fetch_subtitle_text(self, tid: int, *, fmt: str = "ass") -> tuple[str, str]:
            mod = tid % 10
            text = ass_ac if mod == 1 else (ass_cr if mod == 2 else ass_ru)
            return text, f"https://smotret-anime.app/translations/{fmt}/{tid}"

        def public_subtitle_url(self, tid: int, fmt: str = "ass") -> str:
            return f"https://smotret-anime.app/translations/{fmt}/{tid}"

    settings = Settings(
        data_dir=tmp_path,
        use_keyring=False,
        _anime365_token_override="",
        _anilist_token_override="",
    )
    store = Store(settings.db_path)
    await store.open()
    await store.upsert_series_batch(
        [
            {
                "series_id": 571,
                "anilist_id": 6702,
                "mal_id": 6702,
                "title_romaji": "FAIRY TAIL",
                "is_active": 1,
            }
        ]
    )
    ctx = AppContext(settings=settings, store=store, a365=cast(Any, FakeMultiSubA365()))
    svc = Anime365Service(ctx)
    try:
        # 1. get_episode_subtitles compact + author_pattern + dual-sub alignment
        sub = await svc.get_episode_subtitles(
            series_id=571,
            episode_number=3,
            primary_lang="subEn",
            secondary_lang="subRu",
            author_pattern="Crunchyroll",
        )
        assert sub["primary"]["authors"] == "Crunchyroll"
        assert "lines_text" in sub and "lines" not in sub
        assert (
            "12:19 [0] All right! I'm all fired up! || Отлично, я аж воспылал!" in sub["lines_text"]
        )

        # Non-matching author_pattern errors cleanly with available list
        with pytest.raises(Exception, match="Available:"):
            await svc.get_episode_subtitles(
                series_id=571,
                episode_number=3,
                primary_lang="subEn",
                author_pattern="NonExistentGroup",
            )

        # 2. index_subtitles with episode_start=3 & all_translations=True indexes both A&C & CR
        idx = await svc.index_subtitles(
            series_id=571,
            lang="subEn",
            episode_start=3,
            episodes_per_series=5,
            all_translations=True,
        )
        assert idx["episodes_indexed"] == 1
        assert idx["translations_indexed"] == 2

        # Batch mode rejects all_translations=True
        with pytest.raises(Exception, match="single anime"):
            await svc.index_subtitles(
                from_list_status="COMPLETED",
                all_translations=True,
            )

        # 3. search_quotes finds BOTH fansub & Crunchyroll in compact deduped format!
        q_compact = await svc.search_quotes(query='"fired up"', series_id=571)
        assert q_compact["total"] == 1
        assert q_compact["series"]["571"]["title"] == "FAIRY TAIL"
        assert q_compact["translations"]["41302"]["authors"] == "Crunchyroll"
        assert "tr:41302 ep3 12:19 [0]" in q_compact["matches"][0]

        q_json = await svc.search_quotes(query='"fired up"', series_id=571, output_format="json")
        assert len(json.dumps(q_compact)) < len(json.dumps(q_json))

        # 4. Sync stdlib offline FTS5 search matches async result
        q_sync = search_quotes_sync(settings.db_path, '"fired up"', series_ids=[571])
        assert q_sync["total"] == 1
        assert q_sync["matches"][0]["translation_id"] == 41302
    finally:
        await store.close()
