# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""Real-payload contract tests, `subs audit` tests, and full Typer CLI surface smoke tests."""

from __future__ import annotations

import ast
import json
import re
import shlex
import tomllib
from pathlib import Path
from typing import Any, cast

import pytest
import typer.main
from typer.testing import CliRunner

import anime365_cli
import anime365_cli.cli as cli_mod
import anime365_cli.cli_output as cli_output_mod
from anime365_cli.anime365_client import (
    Anime365Client,
    EmbedTranslation,
    Episode,
    Series,
    StreamOption,
    Translation,
    parse_moment_html,
    parse_moment_id,
)
from anime365_cli.cli_output import (
    render_anki_mine_text,
    render_difficulty_text,
    render_index_refresh_text,
    render_lists_text,
    render_media_capture_text,
    render_moment_text,
    render_plan_text,
    render_play_text,
    render_prefs_text,
    render_quotes_text,
    render_search_text,
    render_show_text,
    render_skill_text,
    render_status_text,
    render_subs_audit_text,
    render_subs_index_text,
    render_subs_text,
    render_sync_text,
    render_update_text,
    render_watch_stats_text,
)
from anime365_cli.config import Settings
from anime365_cli.db import Store, search_quotes_sync
from anime365_cli.runtime import AppContext
from anime365_cli.service import Anime365Service
from anime365_cli.subtitles import _detect_duplicate_tracks, analyze_raw_subtitle_metrics

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).parent / "fixtures"
runner = CliRunner()


def _make_ass(
    events: list[tuple[str, str, str, str]], extra_styles: list[str] | None = None
) -> str:
    styles = [
        "Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,"
        "0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1",
        "Style: Signs,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,"
        "0,0,0,0,100,100,0,0,1,2,2,8,10,10,10,1",
        *(extra_styles or []),
    ]
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        *styles,
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        *(f"Dialogue: 0,{s},{e},{st},,0,0,0,,{txt}" for s, e, st, txt in events),
    ]
    return "\n".join(lines) + "\n"


@pytest.mark.asyncio
async def test_real_fribb_fixture_ingests_cleanly(tmp_path: Path) -> None:
    rows = json.loads((FIXTURES / "fribb_sample.json").read_text(encoding="utf-8"))
    assert len(rows) >= 2
    assert any(isinstance(r.get("themoviedb_id"), dict) for r in rows)
    assert any(isinstance(r.get("imdb_id"), list) for r in rows)

    store = Store(tmp_path / "fribb.db")
    await store.open()
    try:
        inserted = await store.replace_fribb_map(rows)
        assert inserted == len(rows)
        first_mal = next(r["mal_id"] for r in rows if r.get("mal_id"))
        hit = await store.lookup_fribb_by_mal(first_mal)
        assert hit is not None
        assert hit["mal_id"] == first_mal
    finally:
        await store.close()


def test_real_anime365_wire_fixture_validates() -> None:
    payload = json.loads((FIXTURES / "anime365_contract.json").read_text(encoding="utf-8"))

    series = Series.model_validate(payload["series"])
    assert series.id == 30071
    assert series.episodes and len(series.episodes) >= 1

    trs = [Translation.model_validate(row) for row in payload["translations"]]
    assert len(trs) >= 1
    assert all(t.id > 0 and t.type == "subRu" for t in trs)

    sparse = Translation.model_validate(payload["php_sparse_translation"])
    assert sparse.authors_list == ["Anfei", "RichDub", "Nall"]
    assert sparse.episode is None and sparse.series is None

    empty_titles = Series.model_validate(payload["php_empty_titles_series"])
    assert empty_titles.titles is None
    assert empty_titles.episodes is not None
    assert [e.id for e in empty_titles.episodes] == [1001, 1003]


def test_analyze_raw_subtitle_metrics_detects_gaps_signs_ads_and_ignores_overlaps() -> None:
    long_ad = "Перевод выполнен https://vk.com/example " + ("очень длинный рекламный хвост " * 5)
    ass = _make_ass(
        [
            ("0:00:05.00", "0:00:08.00", "Signs", long_ad),
            ("0:00:08.50", "0:00:10.00", "Signs", long_ad),
            ("0:00:10.00", "0:02:00.00", "Default", "Длинная фоновая реплика"),
            ("0:00:12.00", "0:00:15.00", "Default", "Короткая одновременная реплика"),
            ("0:01:50.00", "0:01:55.00", "Default", "Реплика внутри длинной"),
            ("0:04:10.00", "0:04:15.00", "Default", "После настоящей дыры в две минуты"),
            ("0:04:16.00", "0:04:20.00", "Default", "Надо подписывать этот договор."),
            ("0:12:00.00", "0:12:05.00", "Default", "Финал серии."),
        ]
    )
    metrics, lines, norm = analyze_raw_subtitle_metrics(ass, fmt="ass", gap_threshold_ms=45_000)
    assert metrics["dialogue_lines"] == 6
    assert metrics["sign_lines"] == 2
    assert metrics["styles_count"] == 2
    # Repeated >120-char ad deduplicated to 1 sample; normal middle dialogue "подписывать" ignored
    assert metrics["ad_hits"] == 2
    assert len(metrics["ad_samples"]) == 1
    assert "vk.com/example" in metrics["ad_samples"][0]
    # Overlapping lines inside [00:10, 02:00] must NOT trigger a bogus gap
    gap_pairs = [(g["start"], g["end"]) for g in metrics["large_gaps"]]
    assert ("02:00", "04:10") in gap_pairs
    assert all(start != "00:15" for start, _ in gap_pairs)
    assert len(lines) == 6
    assert "длинная фоновая реплика" in norm


def test_duplicate_detection_does_not_truncate_past_12k_chars() -> None:
    prefix = "слово " * 2200  # >13,200 chars
    bd_full = prefix + ("бонусная сцена бд " * 120)
    tv_cut = prefix
    rows: list[tuple[dict[str, Any], list[dict[str, Any]], str]] = [
        (
            {"translation_id": 1, "status": "ok", "duplicate_of": None, "similarity_pct": None},
            [],
            bd_full,
        ),
        (
            {"translation_id": 2, "status": "ok", "duplicate_of": None, "similarity_pct": None},
            [],
            tv_cut,
        ),
    ]
    out_rows, _, dup_map = _detect_duplicate_tracks(rows)
    assert out_rows[1]["duplicate_of"] is None
    assert 2 not in dup_map


def test_subs_audit_cold_warm_cache_gaps_dupes_hardsub_and_fts_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    full_bd_events = [
        ("0:00:10.00", "0:00:13.00", "Signs", "SIGN_DO_NOT_POLLUTE_FTS"),
        ("0:00:20.00", "0:00:24.00", "Default", "Привет, начнём приключение!"),
        ("0:04:00.00", "0:04:05.00", "Default", "Эта битва будет жаркой."),
        ("0:08:00.00", "0:08:05.00", "Default", "Мы не отступим ни на шаг!"),
        ("0:12:00.00", "0:12:05.00", "Default", "Держи меч крепче."),
        ("0:16:00.00", "0:16:05.00", "Default", "Победа за нами!"),
        ("0:26:45.00", "0:26:50.00", "Default", "До следующей серии."),
    ]
    # Identical script reuploaded by another group -> should be flagged duplicate_of=101
    dupe_events = list(full_bd_events)
    # TV cut with VK ad and missing BD ending
    tv_ad_events = [
        ("0:00:10.00", "0:00:13.00", "Signs", "Группа ВК: vk.com/badsub"),
        ("0:00:20.00", "0:00:24.00", "Default", "Эй, пошли гулять."),
        ("0:04:00.00", "0:04:05.00", "Default", "Слишком скучный перевод."),
        ("0:08:00.00", "0:08:05.00", "Default", "Совсем другой текст."),
        ("0:23:55.00", "0:24:00.00", "Default", "Конец ТВ версии."),
    ]
    en_ref_events = [
        ("0:00:20.00", "0:00:24.00", "Default", "Hey, let's start the adventure!"),
        ("0:04:00.00", "0:04:05.00", "Default", "This fight is going to be intense."),
        ("0:08:00.00", "0:08:05.00", "Default", "We won't back down!"),
        ("0:12:00.00", "0:12:05.00", "Default", "Hold your sword tight."),
        ("0:16:00.00", "0:16:05.00", "Default", "Victory is ours!"),
        ("0:26:45.00", "0:26:50.00", "Default", "See you next episode."),
    ]

    sub_payloads = {
        101: _make_ass(full_bd_events),
        102: _make_ass(dupe_events),
        103: _make_ass(tv_ad_events),
        201: _make_ass(en_ref_events),
    }

    trs_list = [
        Translation(
            id=101,
            seriesId=8814,
            episodeId=52041,
            type="subRu",
            qualityType="bd",
            height=1080,
            priority=50,
            authorsSummary="HSTeam",
            episode=Episode(id=52041, episodeInt="7", episodeType="tv", isActive=1),
        ),
        Translation(
            id=102,
            seriesId=8814,
            episodeId=52041,
            type="subRu",
            qualityType="bd",
            height=720,
            priority=30,
            authorsSummary="Chirito",
            episode=Episode(id=52041, episodeInt="7", episodeType="tv", isActive=1),
        ),
        Translation(
            id=103,
            seriesId=8814,
            episodeId=52041,
            type="subRu",
            qualityType="tv",
            height=720,
            priority=20,
            authorsSummary="BadSub",
            episode=Episode(id=52041, episodeInt="7", episodeType="tv", isActive=1),
        ),
        Translation(
            id=104,
            seriesId=8814,
            episodeId=52041,
            type="subRu",
            qualityType="tv",
            height=720,
            priority=10,
            authorsSummary="HardsubOnly",
            episode=Episode(id=52041, episodeInt="7", episodeType="tv", isActive=1),
        ),
        Translation(
            id=201,
            seriesId=8814,
            episodeId=52041,
            type="subEn",
            qualityType="bd",
            height=1080,
            priority=50,
            authorsSummary="FFF",
            episode=Episode(id=52041, episodeInt="7", episodeType="tv", isActive=1),
        ),
    ]

    fetch_calls = 0

    class FakeAuditA365:
        has_token = False

        async def get_series_by_id(self, series_id: int, **_: Any) -> Series:
            return Series(
                id=series_id,
                episodes=[Episode(id=52041, episodeInt="7", episodeType="tv", isActive=1)],
            )

        async def get_translations_for_episodes(
            self, ep_ids: list[int], *, translation_type: str | None = None, **_: Any
        ) -> list[Translation]:
            if translation_type:
                return [t for t in trs_list if t.type == translation_type]
            return list(trs_list)

        async def get_translation_by_id(self, tid: int, **_: Any) -> Translation:
            return next(t for t in trs_list if int(t.id) == tid)

        async def fetch_subtitle_text(self, tid: int, *, fmt: str = "ass") -> tuple[str, str]:
            nonlocal fetch_calls
            fetch_calls += 1
            if tid not in sub_payloads:
                raise RuntimeError(f"No downloadable {fmt} softsubs for {tid}")
            return sub_payloads[tid], f"https://example.com/{tid}.{fmt}"

        async def aclose(self) -> None:
            return

    def make_ctx() -> AppContext:
        cfg = Settings(data_dir=tmp_path, use_keyring=False)
        return AppContext(settings=cfg, a365=cast(Any, FakeAuditA365()))

    monkeypatch.setattr(cli_mod, "_create_context", make_ctx)

    # 1. Cold-cache full episode audit
    r1 = runner.invoke(
        cli_mod.app,
        ["subs", "audit", "--a365", "8814", "--ep", "7", "--lang", "subRu", "--samples", "4"],
    )
    assert r1.exit_code == 0, r1.stderr
    data = json.loads(r1.stdout)
    assert data["series_id"] == 8814
    assert data["episode_number"] == 7
    assert data["tracks_total"] == 4
    assert data["reference"]["translation_id"] == 201
    assert Path(data["reference"]["raw_path"]).is_file()

    by_tid = {t["translation_id"]: t for t in data["tracks"]}
    assert by_tid[101]["status"] == "ok"
    assert Path(by_tid[101]["raw_path"]).is_file()
    assert by_tid[101]["dialogue_lines"] == 6
    assert by_tid[101]["sign_lines"] == 1
    assert by_tid[101]["last_ts"] == "26:50"
    assert by_tid[101]["ad_hits"] == 0
    assert by_tid[101]["duplicate_of"] is None

    assert by_tid[102]["duplicate_of"] == 101
    assert by_tid[102]["similarity_pct"] >= 99.0

    assert by_tid[103]["ad_hits"] == 1
    assert by_tid[103]["last_ts"] == "24:00"
    assert by_tid[103]["duplicate_of"] is None

    assert by_tid[104]["status"] == "hardsub_or_unavailable"

    assert len(data["samples"]) >= 2
    assert all(s["tracks"]["102"] == "=101" for s in data["samples"])
    assert any(s.get("ref") for s in data["samples"])

    # 2. Warm-cache JSON parity: identical payload and zero re-downloads of cached ok tracks
    cold_fetches = fetch_calls
    r_warm = runner.invoke(
        cli_mod.app,
        ["subs", "audit", "--a365", "8814", "--ep", "7", "--lang", "subRu", "--samples", "4"],
    )
    assert r_warm.exit_code == 0, r_warm.stderr
    assert json.loads(r_warm.stdout) == data
    # Only the failed hardsub track (104, ass+vtt = 2 calls) retries; 0 ok tracks re-fetched.
    assert fetch_calls - cold_fetches == 2

    # 3. Text output includes tracks AND samples
    r2 = runner.invoke(
        cli_mod.app,
        ["subs", "audit", "--a365", "8814", "--ep", "7", "--lang", "subRu", "--text"],
    )
    assert r2.exit_code == 0, r2.stderr
    assert "HSTeam" in r2.stdout and "dup=101" in r2.stdout and "UNAVAILABLE" in r2.stdout
    assert "Samples:" in r2.stdout

    sign_hit = search_quotes_sync(tmp_path / "state.db", "SIGN_DO_NOT_POLLUTE_FTS")
    assert sign_hit["total"] == 0
    dlg_hit = search_quotes_sync(tmp_path / "state.db", "приключение")
    assert dlg_hit["total"] >= 1

    # 4. Standalone --tids + --ref-lang none works and reports actual track lang + total
    r3 = runner.invoke(
        cli_mod.app,
        ["subs", "audit", "--tids", "201", "--max-tracks", "1", "--samples", "2"],
    )
    assert r3.exit_code == 0, r3.stderr
    d3 = json.loads(r3.stdout)
    assert d3["lang"] == "subEn"
    assert d3["reference"] is None

    r4 = runner.invoke(
        cli_mod.app,
        ["subs", "audit", "--tids", "101,102,103", "--max-tracks", "2", "--ref-lang", "none"],
    )
    assert r4.exit_code == 0, r4.stderr
    d4 = json.loads(r4.stdout)
    assert d4["tracks_total"] == 3
    assert d4["tracks_audited"] == 2
    assert [t["translation_id"] for t in d4["tracks"]] == [101, 102]

    # 5. Multi-episode --tids keeps per-track episode_int intact in SQLite (no overwrite)
    trs_list.append(
        Translation(
            id=301,
            seriesId=8814,
            episodeId=52042,
            type="subRu",
            qualityType="bd",
            height=1080,
            priority=50,
            authorsSummary="HSTeam",
            episode=Episode(id=52042, episodeInt="8", episodeType="tv", isActive=1),
        )
    )
    sub_payloads[301] = _make_ass(full_bd_events)
    r_multi = runner.invoke(
        cli_mod.app,
        ["subs", "audit", "--tids", "101,301", "--ref-lang", "none", "--samples", "0"],
    )
    assert r_multi.exit_code == 0, r_multi.stderr
    import sqlite3

    conn = sqlite3.connect(tmp_path / "state.db")
    try:
        ep_map = dict(
            conn.execute(
                "SELECT translation_id, episode_int FROM subtitle_docs "
                "WHERE translation_id IN (101, 301)"
            ).fetchall()
        )
    finally:
        conn.close()
    assert ep_map == {101: 7, 301: 8}

    # 6. Error semantics: missing target / bad --tids -> exit 2, missing lang -> exit 3
    assert runner.invoke(cli_mod.app, ["subs", "audit"]).exit_code == 2
    assert runner.invoke(cli_mod.app, ["subs", "audit", "--tids", "abc"]).exit_code == 2
    assert runner.invoke(cli_mod.app, ["subs", "audit", "--tids", "0,-1"]).exit_code == 2
    assert (
        runner.invoke(
            cli_mod.app, ["subs", "audit", "--a365", "8814", "--ep", "7", "--lang", "subUk"]
        ).exit_code
        == 3
    )


def test_subs_audit_signs_cyrillic_camelcase_pos_and_tv_bd_offset_alignment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Real-world ASS edge cases from Dungeon Meshi:
    # - CamelCase sign style (`MarySigns`) + `\pos()` glyph noise (`BBBBBB BBBBBB`)
    # - Cyrillic sign/OP styles (`Надписи`, `Опенинг`, `Название2`)
    # - Safe dialogue styles that contain substrings like `Design` / `Signal` must NOT be dropped
    # - TV track shifted +11.0s relative to BD reference (with a 00:00 VK/TG ad at the top)
    ref_events = [
        ("0:00:01.00", "0:00:05.00", "MarySigns", r"{\pos(300,200)}BBBBBB BBBBBB"),
        ("0:00:03.60", "0:00:07.00", "Default", "It all started in a small village."),
        ("0:01:00.00", "0:01:04.00", "Default", "Stand fast, everyone!"),
        ("0:03:00.00", "0:03:04.00", "Default", "We have no money left."),
        ("0:07:10.00", "0:07:15.00", "Default", "Adventurers gather on this floor."),
        ("0:11:20.00", "0:11:25.00", "MarySigns", r"{\pos(500,400)}BBBBBB BBBBBB"),
        ("0:11:23.00", "0:11:27.00", "Default", "Here is the anatomy of a slime."),
        ("0:13:34.00", "0:13:37.00", "Default", "Give me some too!"),
        ("0:18:24.00", "0:18:28.00", "Default", "The plant does not digest prey."),
        ("0:22:40.00", "0:22:44.00", "Default", "Let's head deeper tomorrow."),
    ]
    bd_ru_events = [
        ("0:00:01.00", "0:00:03.00", "Опенинг", "Песня опенинга"),
        ("0:00:02.00", "0:00:04.00", "Надписи", "Подземелье вкусностей"),
        ("0:00:02.50", "0:00:04.50", "Название2", "Глава 1"),
        ("0:00:03.60", "0:00:07.00", "Общий", "Всё началось в маленькой деревушке."),
        ("0:01:00.00", "0:01:04.00", "Design", "Держитесь, ребята!"),
        ("0:03:00.00", "0:03:04.00", "Signal", "У нас не осталось денег."),
        ("0:07:10.00", "0:07:15.00", "Общий", "На этом этаже собираются авантюристы."),
        ("0:11:23.00", "0:11:27.00", "Общий", "Вот строение слизня."),
        ("0:13:34.00", "0:13:37.00", "Общий", "Дайте мне попробовать!"),
        ("0:18:24.00", "0:18:28.00", "Общий", "Растение не переваривает добычу."),
        ("0:22:40.00", "0:22:44.00", "Общий", "Завтра спустимся глубже."),
    ]
    # Shifted +11.0s (TV broadcast intro) + edge ad at 00:00 + FrierenSigns + \move sign
    tv_ru_events = [
        ("0:00:00.00", "0:00:03.00", "Default", "Перевод от t.me/example — подписывайтесь!"),
        ("0:00:04.00", "0:00:06.00", "FrierenSigns", "Вывеска таверны"),
        ("0:00:05.00", "0:00:07.00", "Default", r"{\move(10,10,50,50)}Анимированная табличка"),
        ("0:00:14.60", "0:00:18.00", "Default", "Всё началось в небольшой деревне."),
        ("0:01:11.00", "0:01:15.00", "Default", "Держитесь все!"),
        ("0:03:11.00", "0:03:15.00", "Default", "Мы совсем на мели."),
        ("0:07:21.00", "0:07:26.00", "Default", "Здесь полно торговцев и искателей."),
        ("0:11:34.00", "0:11:38.00", "Default", "Так устроен слизень."),
        ("0:13:45.00", "0:13:48.00", "Default", "И мне дайте!"),
        ("0:18:35.00", "0:18:39.00", "Default", "Цветок не переваривает жертву."),
        ("0:22:51.00", "0:22:55.00", "Default", "Пойдём глубже завтра."),
    ]
    _style_tail = (
        ",Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,"
        "0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1"
    )
    extra_styles = [
        f"Style: {name}{_style_tail}"
        for name in (
            "MarySigns",
            "FrierenSigns",
            "Надписи",
            "Опенинг",
            "Название2",
            "Общий",
            "Design",
            "Signal",
        )
    ]
    payloads = {
        701: _make_ass(bd_ru_events, extra_styles=extra_styles),
        702: _make_ass(tv_ru_events, extra_styles=extra_styles),
        801: _make_ass(ref_events, extra_styles=extra_styles),
    }
    trs_list = [
        Translation(
            id=701,
            seriesId=30071,
            episodeId=304698,
            type="subRu",
            qualityType="bd",
            height=1080,
            priority=50,
            authorsSummary="Katsura",
            episode=Episode(id=304698, episodeInt="1", episodeType="tv", isActive=1),
        ),
        Translation(
            id=702,
            seriesId=30071,
            episodeId=304698,
            type="subRu",
            qualityType="tv",
            height=1080,
            priority=40,
            authorsSummary="Sanae",
            episode=Episode(id=304698, episodeInt="1", episodeType="tv", isActive=1),
        ),
        Translation(
            id=801,
            seriesId=30071,
            episodeId=304698,
            type="subEn",
            qualityType="bd",
            height=1080,
            priority=50,
            authorsSummary="MTBB",
            episode=Episode(id=304698, episodeInt="1", episodeType="tv", isActive=1),
        ),
    ]

    class FakeOffsetA365:
        has_token = False

        async def get_series_by_id(self, series_id: int, **_: Any) -> Series:
            return Series(
                id=series_id,
                episodes=[Episode(id=304698, episodeInt="1", episodeType="tv", isActive=1)],
            )

        async def get_translations_for_episodes(
            self, ep_ids: list[int], *, translation_type: str | None = None, **_: Any
        ) -> list[Translation]:
            return [t for t in trs_list if not translation_type or t.type == translation_type]

        async def fetch_subtitle_text(self, tid: int, *, fmt: str = "ass") -> tuple[str, str]:
            return payloads[tid], f"https://example.com/{tid}.{fmt}"

        async def aclose(self) -> None:
            return

    def make_ctx() -> AppContext:
        cfg = Settings(data_dir=tmp_path, use_keyring=False)
        return AppContext(settings=cfg, a365=cast(Any, FakeOffsetA365()))

    monkeypatch.setattr(cli_mod, "_create_context", make_ctx)

    r_json = runner.invoke(
        cli_mod.app,
        ["subs", "audit", "--a365", "30071", "--ep", "1", "--lang", "subRu", "--samples", "6"],
    )
    assert r_json.exit_code == 0, r_json.stderr
    data = json.loads(r_json.stdout)

    # Reference excludes MarySigns (`BBBBBB BBBBBB`) -> 8 clean dialogue lines
    assert data["reference"]["dialogue_lines"] == 8
    assert all("BBBBBB" not in (s.get("ref") or "") for s in data["samples"])

    by_tid = {t["translation_id"]: t for t in data["tracks"]}
    # Katsura: 3 Cyrillic signs/OPs filtered; 8 dialogue lines kept (incl. Design & Signal).
    assert by_tid[701]["sign_lines"] == 3
    assert by_tid[701]["dialogue_lines"] == 8
    assert by_tid[701]["offset_s"] == 0.0

    # Sanae: FrierenSigns + \move sign filtered, +11.0s offset detected despite 00:00 ad line
    assert by_tid[702]["sign_lines"] == 2
    assert by_tid[702]["dialogue_lines"] == 9
    assert by_tid[702]["ad_hits"] == 1
    assert by_tid[702]["offset_s"] == pytest.approx(11.0, abs=0.5)

    # Aligned samples match the corresponding shifted Russian line (not None or wrong scene).
    slime_sample = next((s for s in data["samples"] if "slime" in (s.get("ref") or "")), None)
    assert slime_sample is not None
    assert "слизн" in (slime_sample["tracks"]["701"] or "").lower()
    assert "слиз" in (slime_sample["tracks"]["702"] or "").lower()

    # Text output displays offset_s and ad_samples snippet
    r_txt = runner.invoke(
        cli_mod.app,
        [
            "subs",
            "audit",
            "--a365",
            "30071",
            "--ep",
            "1",
            "--lang",
            "subRu",
            "--samples",
            "6",
            "--text",
        ],
    )
    assert r_txt.exit_code == 0, r_txt.stderr
    assert "off=+11.0s" in r_txt.stdout
    assert "ad: Перевод от t.me/example" in r_txt.stdout

    # FTS5 stays clean (zero MarySigns or Cyrillic sign leaks)
    assert search_quotes_sync(tmp_path / "state.db", "BBBBBB")["total"] == 0
    assert search_quotes_sync(tmp_path / "state.db", "Подземелье")["total"] == 0

    # Simulate stale pre-existing SQLite subtitle_lines row with old polluted MarySigns entry
    # and verify warm-cache audit still returns clean reference lines from raw_path.
    import sqlite3

    conn = sqlite3.connect(tmp_path / "state.db")
    try:
        conn.execute(
            "INSERT INTO subtitle_lines(translation_id, line_index, start_ms, end_ms, style, text) "
            "VALUES (801, 999, 680000, 685000, 'MarySigns', 'BBBBBB BBBBBB')"
        )
        conn.commit()
    finally:
        conn.close()

    r_warm = runner.invoke(
        cli_mod.app,
        ["subs", "audit", "--a365", "30071", "--ep", "1", "--lang", "subRu", "--samples", "6"],
    )
    assert r_warm.exit_code == 0, r_warm.stderr
    assert json.loads(r_warm.stdout) == data


def test_moment_parsing_mirror_failover_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx
    import respx

    # 1. ID and URL parsing
    assert parse_moment_id("248824") == (248824, None)
    assert parse_moment_id("https://smotret-anime.org/moments/248824") == (
        248824,
        "https://smotret-anime.org",
    )
    assert parse_moment_id("https://smotret-anime.co/moments/embed/248824?x=1") == (
        248824,
        "https://smotret-anime.co",
    )
    assert parse_moment_id("https://smotret-anime.org/moments/download/248824?format=mp4") == (
        248824,
        "https://smotret-anime.org",
    )
    for bad in ("", "0", "-5", "https://example.com/catalog/123", "not-a-moment"):
        with pytest.raises(ValueError):
            parse_moment_id(bad)

    # 2. Recorded real HTML fixture parsing
    fx = json.loads((FIXTURES / "anime365_moment.json").read_text(encoding="utf-8"))
    parsed = parse_moment_html(
        fx["page_html"],
        fx["embed_html"],
        moment_id=fx["moment_id"],
        site_url=fx["site_url"],
    )
    assert parsed["moment_id"] == 248824
    assert parsed["title"] == "Наратор"
    assert parsed["series_id"] == 21189
    assert parsed["episode_id"] == 249378
    assert parsed["episode_number"] == 1
    assert parsed["author"] == "Gridness"
    assert parsed["video_width"] == 1920
    assert parsed["video_height"] == 1080
    assert parsed["download_heights"] == [1080, 720, 360]
    assert parsed["available_heights"] == [1080, 720, 360]
    assert len(parsed["streams"]) == 3

    # 3. Mirror failover when first mirror redirects to /users/login (like smotret-anime.app)
    with respx.mock(assert_all_called=False) as router:
        router.get("https://smotret-anime.app/moments/248824").mock(
            return_value=httpx.Response(
                302, headers={"Location": "https://smotret-anime.app/users/login"}
            )
        )
        router.get("https://smotret-anime.app/users/login").mock(
            return_value=httpx.Response(200, text="<html><body>Login .m-moment-view</body></html>")
        )
        router.get("https://smotret-anime.co/moments/248824").mock(
            return_value=httpx.Response(200, text=fx["page_html"])
        )
        router.get("https://smotret-anime.co/moments/embed/248824").mock(
            return_value=httpx.Response(200, text=fx["embed_html"])
        )
        router.get("https://smotret-anime.co/moments/999999999").mock(
            return_value=httpx.Response(404, text="Not found")
        )
        router.get("https://smotret-anime.app/moments/999999999").mock(
            return_value=httpx.Response(404, text="Not found")
        )

        # Pre-seed series_index so CLI enriches anilist_id/mal_id with zero extra API calls.
        import asyncio

        cfg = Settings(
            data_dir=tmp_path,
            use_keyring=False,
            _anime365_token_override="",
            _anilist_token_override="",
        )

        async def _seed() -> None:
            st = Store(cfg.db_path)
            await st.open()
            try:
                await st.upsert_series_batch(
                    [
                        {
                            "series_id": 21189,
                            "anilist_id": 110355,
                            "mal_id": 40059,
                            "title_romaji": "Golden Kamuy 3rd Season",
                            "title_ru": "Золотое божество 3 сезон",
                        }
                    ]
                )
            finally:
                await st.close()

        asyncio.run(_seed())

        def make_ctx() -> AppContext:
            a3 = Anime365Client(cfg)
            return AppContext(settings=cfg, a365=a3)

        monkeypatch.setattr(cli_mod, "_create_context", make_ctx)

        # Default --streams summary: heights only, zero signed CDN URLs
        r_sum = runner.invoke(cli_mod.app, ["moment", "https://smotret-anime.co/moments/248824"])
        assert r_sum.exit_code == 0, r_sum.stderr
        d_sum = json.loads(r_sum.stdout)
        assert d_sum["series_id"] == 21189
        assert d_sum["anilist_id"] == 110355
        assert d_sum["episode_number"] == 1
        assert d_sum["available_heights"] == [1080, 720, 360]
        assert "streams" not in d_sum
        assert "cdn.example" not in r_sum.stdout

        # --streams all exposes streams
        r_all = runner.invoke(cli_mod.app, ["moment", "248824", "--streams", "all"])
        assert r_all.exit_code == 0, r_all.stderr
        d_all = json.loads(r_all.stdout)
        assert len(d_all["streams"]) == 3
        assert d_all["streams"][0]["height"] == 1080

        # --text concise non-JSON output
        r_txt = runner.invoke(cli_mod.app, ["moment", "248824", "--text"])
        assert r_txt.exit_code == 0, r_txt.stderr
        assert "moment:248824 | Наратор (s:21189 ep1 al:110355" in r_txt.stdout
        assert "by=Gridness" in r_txt.stdout
        assert "None" not in r_txt.stdout

        # Invalid URL -> EXIT_USAGE (2) before network; 404 -> EXIT_NOT_FOUND (3)
        assert runner.invoke(cli_mod.app, ["moment", "not-a-moment"]).exit_code == 2
        assert runner.invoke(cli_mod.app, ["moment", "999999999"]).exit_code == 3


def test_launchd_status_tails_recent_daemon_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    log_file = log_dir / "sync-daemon.log"
    log_file.write_text(
        "\n".join(f"[sync r{i}] ok" for i in range(1, 9)) + "\n",
        encoding="utf-8",
    )
    plist_file = tmp_path / "io.gridness.anime365.sync.plist"
    plist_file.write_text("plist", encoding="utf-8")

    monkeypatch.setenv("ANIME365_LOG_DIR", str(log_dir))
    monkeypatch.setattr(cli_mod.sys, "platform", "darwin")
    monkeypatch.setattr(cli_mod, "LAUNCHD_PLIST_PATH", plist_file)

    class _FakeCompleted:
        stdout = '"PID" = 12345;'
        stderr = ""

    monkeypatch.setattr(cli_mod.subprocess, "run", lambda *a, **kw: _FakeCompleted())

    res = runner.invoke(cli_mod.app, ["launchd", "status"])
    assert res.exit_code == 0, res.stderr
    assert "installed" in res.stdout
    assert "Recent log (" in res.stdout
    assert "[sync r4] ok" in res.stdout
    assert "[sync r8] ok" in res.stdout
    assert "[sync r3] ok" not in res.stdout


def test_every_cli_command_help_and_schema_succeed() -> None:
    root = typer.main.get_command(cli_mod.app)
    paths: list[list[str]] = [[]]

    def _walk(cmd: Any, prefix: list[str]) -> None:
        sub_commands = getattr(cmd, "commands", None)
        if isinstance(sub_commands, dict):
            for name, sub in sub_commands.items():
                paths.append([*prefix, name])
                _walk(sub, [*prefix, name])

    _walk(root, [])
    assert len(paths) >= 20

    for cmd_path in paths:
        res = runner.invoke(cli_mod.app, [*cmd_path, "--help"])
        assert res.exit_code == 0, f"{cmd_path} --help failed: {res.stdout}\n{res.stderr}"

    r_schema = runner.invoke(cli_mod.app, ["schema"])
    assert r_schema.exit_code == 0, r_schema.stderr
    schema = json.loads(r_schema.stdout)
    cmd_names = {c["command"] for c in schema["commands"]}
    assert "subs audit" in cmd_names
    assert "show" in cmd_names
    assert "play" in cmd_names


def test_prefs_list_filters_and_text_rendering(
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

    for args in (
        ["prefs", "set", "global", "--type", "subRu", "--quality", "bd"],
        [
            "prefs",
            "set",
            "a365:2336",
            "--type",
            "subRu",
            "--author",
            "Reanimedia",
            "--quality",
            "bd",
        ],
        ["prefs", "set", "a365:2336", "--ep", "7", "--type", "subRu", "--author", "HSTeam"],
        # Prefix-collision trap: a365:23360 must NOT match --a365 2336
        ["prefs", "set", "a365:23360", "--type", "voiceEn", "--author", "Other"],
        ["prefs", "set", "al:2001", "--type", "subEn", "--min-height", "1080"],
    ):
        r = runner.invoke(cli_mod.app, args)
        assert r.exit_code == 0, r.stderr

    r_a365 = runner.invoke(cli_mod.app, ["prefs", "list", "--a365", "2336"])
    assert r_a365.exit_code == 0, r_a365.stderr
    keys_2336 = [p["scope_key"] for p in json.loads(r_a365.stdout)["preferences"]]
    assert keys_2336 == ["a365:2336", "a365:2336:ep:7"]

    r_al = runner.invoke(cli_mod.app, ["prefs", "list", "--al", "2001"])
    assert r_al.exit_code == 0, r_al.stderr
    assert [p["scope_key"] for p in json.loads(r_al.stdout)["preferences"]] == ["al:2001"]

    r_global = runner.invoke(cli_mod.app, ["prefs", "list", "--scope", "global"])
    assert r_global.exit_code == 0, r_global.stderr
    assert [p["scope_key"] for p in json.loads(r_global.stdout)["preferences"]] == ["global"]

    r_txt = runner.invoke(cli_mod.app, ["prefs", "list", "--a365", "2336", "--text"])
    assert r_txt.exit_code == 0, r_txt.stderr
    assert not r_txt.stdout.lstrip().startswith("{")
    assert "a365:2336 | type=subRu | author=Reanimedia | q=bd" in r_txt.stdout
    assert "a365:2336:ep:7 | type=subRu | author=HSTeam" in r_txt.stdout
    assert "updated_at" not in r_txt.stdout

    # Validation errors -> exit code 2
    assert (
        runner.invoke(cli_mod.app, ["prefs", "list", "--a365", "2336", "--al", "2001"]).exit_code
        == 2
    )
    assert runner.invoke(cli_mod.app, ["prefs", "list", "--scope", "bogus"]).exit_code == 2


@pytest.mark.asyncio
async def test_show_ep_and_play_expose_duration_and_streams_summary(tmp_path: Path) -> None:
    payload = json.loads((FIXTURES / "anime365_contract.json").read_text(encoding="utf-8"))
    series = Series.model_validate(payload["series"])
    trs = [Translation.model_validate(row) for row in payload["translations"]]
    assert trs[0].duration is not None and trs[0].duration > 0

    # Add two top-priority synthetic BD tracks (fake-360p -> real-1080p) above real fixture tracks.
    max_prio = max(int(t.priority or 0) for t in trs)
    low_embed_tr = trs[0].model_copy(
        update={"id": 999001, "quality_type": "bd", "height": 1080, "priority": max_prio + 200}
    )
    good_embed_tr = trs[0].model_copy(
        update={"id": 999002, "quality_type": "bd", "height": 1080, "priority": max_prio + 100}
    )
    all_trs = [low_embed_tr, good_embed_tr, *trs]

    class ContractA365:
        has_token = True

        async def get_series_by_id(self, series_id: int, **_: Any) -> Series:
            return series

        async def get_translations_for_episodes(
            self, episode_ids: list[int], **_: Any
        ) -> list[Translation]:
            return list(all_trs)

        async def get_translation_embed(self, translation_id: int) -> EmbedTranslation:
            if translation_id == 999001:
                return EmbedTranslation(
                    embedUrl="https://smotret-anime.co/translations/embed/999001",
                    stream=[
                        StreamOption(height=360, urls=["https://cdn.example/secret-hex-360.mp4"])
                    ],
                )
            return EmbedTranslation(
                embedUrl=f"https://smotret-anime.co/translations/embed/{translation_id}",
                stream=[
                    StreamOption(height=1080, urls=["https://cdn.example/secret-hex-1080.mp4"]),
                    StreamOption(height=720, urls=["https://cdn.example/secret-hex-720.mp4"]),
                ],
            )

        def public_subtitle_url(self, tid: int, fmt: str = "ass") -> str:
            return f"https://smotret-anime.co/translations/{fmt}/{tid}"

    cfg = Settings(data_dir=tmp_path, use_keyring=False, _anime365_token_override="tok")
    store = Store(cfg.db_path)
    ctx = AppContext(settings=cfg, store=store, a365=cast(Any, ContractA365()))
    svc = Anime365Service(ctx)
    try:
        ep_compact = await svc.get_episode_releases(
            series_id=30071, episode_number=1, translation_type="subRu", include_aniskip=False
        )
        first_compact = ep_compact["groups"]["subRu"][0]
        assert first_compact["dur"] == round(float(trs[0].duration))

        ep_full = await svc.get_episode_releases(
            series_id=30071,
            episode_number=1,
            translation_type="subRu",
            include_aniskip=False,
            compact=False,
        )
        assert ep_full["groups"]["subRu"][0]["duration_s"] == round(float(trs[0].duration), 2)

        # --streams summary probes real heights without leaking signed CDN URLs
        summary_res = await svc.resolve_stream_or_play(
            series_id=30071,
            episode_number=1,
            translation_type="subRu",
            launch_player="none",
            include_streams="summary",
        )
        assert summary_res["translation"]["duration_s"] == round(float(trs[0].duration), 2)
        assert summary_res["translation"]["translation_id"] == 999002
        assert summary_res["playback"]["fallback_from"]["translation_id"] == 999001
        assert summary_res["stream"] == {
            "embed_url": "https://smotret-anime.co/translations/embed/999002",
            "available_heights": [1080, 720],
        }
        assert "secret-hex" not in json.dumps(summary_res)

        # Explicit --min-height also probes embed even with --player none --streams none
        min_h_res = await svc.resolve_stream_or_play(
            series_id=30071,
            episode_number=1,
            translation_type="subRu",
            min_height=1080,
            launch_player="none",
            include_streams="none",
        )
        assert min_h_res["translation"]["translation_id"] == 999002
        assert min_h_res["stream"]["available_heights"] == [1080, 720]
        assert "secret-hex" not in json.dumps(min_h_res)

        # Saved studio pref min_height must ALSO trigger embed probing under --player none
        await svc.manage_studio_preferences(
            action="set",
            series_id=30071,
            translation_type="subRu",
            quality_type="bd",
            min_height=1080,
        )
        pref_h_res = await svc.resolve_stream_or_play(
            series_id=30071,
            episode_number=1,
            launch_player="none",
            include_streams="none",
        )
        assert pref_h_res["translation"]["translation_id"] == 999002
        assert pref_h_res["playback"]["fallback_from"]["translation_id"] == 999001
        assert pref_h_res["stream"]["available_heights"] == [1080, 720]
        assert "secret-hex" not in json.dumps(pref_h_res)

        # Service-level series_id on delete targets a365:30071 (never silently deletes global)
        await svc.manage_studio_preferences(action="set", scope="global", translation_type="subEn")
        deleted_show = await svc.manage_studio_preferences(action="delete", series_id=30071)
        assert deleted_show == {"scope": "a365:30071", "deleted": True}
        remaining = await svc.manage_studio_preferences(action="list")
        assert [p["scope_key"] for p in remaining["preferences"]] == ["global"]
        with pytest.raises(Exception, match="episodes"):
            await svc.manage_studio_preferences(action="list", episodes="1")
    finally:
        await ctx.aclose()


def test_text_renderers_produce_concise_non_json_text() -> None:
    rendered_by_name: dict[str, list[str]] = {
        "render_status_text": [
            render_status_text(
                {
                    "version": "0.2.8",
                    "paths": {"data_dir": "/d", "cache_dir": "/c", "log_dir": "/l"},
                    "anilist": {
                        "authenticated": True,
                        "viewer": {"name": "u"},
                        "token": {"days_remaining": 300},
                    },
                    "anime365": {
                        "authenticated": True,
                        "active_mirror": "https://smotret-anime.co",
                        "user": {"name": "u", "is_premium": True},
                    },
                    "cache": {"counts": {"series_index": 100, "sync_baseline": 5}},
                    "recent_sync_events": [
                        {
                            "id": 1,
                            "run_id": "abc",
                            "anilist_id": 101167,
                            "series_id": 18982,
                            "action": "update_anilist",
                            "detail": {
                                "title": "DanMachi II",
                                "payload": {"status": "CURRENT", "progress": 7},
                            },
                        }
                    ],
                }
            )
        ],
        "render_search_text": [
            render_search_text(
                {
                    "anilist": {
                        "count": 2,
                        "items": [
                            {
                                "anilist_id": 21,
                                "series_id": 8762,
                                "title_romaji": "ONE PIECE",
                                "format": "TV",
                                "year": 1999,
                                "episodes": None,
                                "my_list": {"status": "CURRENT", "progress": 0},
                            },
                            {
                                "anilist_id": 999,
                                "series_id": None,
                                "title_romaji": "Upcoming OVA",
                                "format": "ONA",
                                "year": None,
                                "episodes": None,
                                "my_list": None,
                            },
                        ],
                    },
                    "anime365": {
                        "count": 1,
                        "items": [
                            {
                                "series_id": 30071,
                                "anilist_id": None,
                                "title_romaji": "Dungeon Meshi",
                                "title_ru": None,
                                "type": "tv",
                                "year": 2024,
                                "url": "https://smotret-anime.co/catalog/dungeon-meshi-30071",
                            }
                        ],
                    },
                }
            )
        ],
        "render_lists_text": [
            # AniList dict items (previously dumped raw JSONL!)
            render_lists_text(
                {
                    "source": "anilist",
                    "total": 2,
                    "has_more": False,
                    "items": [
                        {
                            "anilist_id": 153518,
                            "mal_id": 52701,
                            "title": "Dungeon Meshi",
                            "title_en": "Delicious in Dungeon",
                            "status": "CURRENT",
                            "progress": 1,
                            "episodes_total": 24,
                            "score_raw": 0,
                            "repeat": 0,
                            "average_score": 85,
                        },
                        {
                            "anilist_id": 21,
                            "mal_id": 21,
                            "title": "ONE PIECE",
                            "title_en": "ONE PIECE",
                            "status": "CURRENT",
                            "progress": 0,
                            "episodes_total": None,
                            "score_raw": 90,
                            "repeat": 1,
                            "average_score": 87,
                        },
                    ],
                }
            ),
            # Anime365 personal list dict items
            render_lists_text(
                {
                    "source": "anime365",
                    "total": 1,
                    "has_more": False,
                    "items": [
                        {
                            "series_id": 30071,
                            "title": "Dungeon Meshi",
                            "status": "watching",
                            "episodes": 1,
                            "score": 8,
                            "rewatches": 0,
                        }
                    ],
                }
            ),
            # Watch-next dict items
            render_lists_text(
                {
                    "source": "watch_next",
                    "count": 1,
                    "items": [
                        {
                            "series_id": 30071,
                            "title": "Dungeon Meshi",
                            "list_status": "watching",
                            "episode_id": 319730,
                            "episode_int": "2",
                            "display_date": "today",
                        }
                    ],
                }
            ),
            # Merged non-diff / --full dict items
            render_lists_text(
                {
                    "source": "merged",
                    "total": 1,
                    "has_more": False,
                    "summary": {
                        "anilist_total": 1,
                        "anime365_total": 1,
                        "in_sync": 0,
                        "out_of_sync": 1,
                        "both_diff": 1,
                        "only_anilist": 0,
                        "only_anime365": 0,
                        "split": 0,
                    },
                    "items": [
                        {
                            "anilist_id": 153518,
                            "series_id": 30071,
                            "title": "Dungeon Meshi",
                            "anilist": {"status": "CURRENT", "progress": 1, "score_raw": 0},
                            "anime365": {"status": "watching", "episodes": 2, "score": 0},
                            "diff_kind": "both_diff",
                        }
                    ],
                }
            ),
        ],
        "render_subs_text": [
            render_subs_text(
                {
                    "series_id": 30071,
                    "episode_number": 1,
                    "primary": {"translation_id": 5585919, "lang": "subRu", "quality_type": "bd"},
                    "window": {"start_line": 0, "end_line": 1, "total_lines": 10},
                    "lines_text": "00:03 [0] Всё началось в деревне.",
                }
            )
        ],
        "render_subs_audit_text": [
            render_subs_audit_text(
                {
                    "series_id": 30071,
                    "episode_number": 1,
                    "lang": "subRu",
                    "tracks_total": 1,
                    "tracks_audited": 1,
                    "reference": {
                        "translation_id": 5260669,
                        "lang": "subEn",
                        "quality_type": "bd",
                        "authors": "MTBB",
                        "dialogue_lines": 458,
                    },
                    "tracks": [
                        {
                            "translation_id": 5547465,
                            "authors": "Sanae",
                            "quality_type": "bd",
                            "height": 1080,
                            "status": "ok",
                            "dialogue_lines": 469,
                            "sign_lines": 35,
                            "styles_count": 6,
                            "last_ts": "25:37",
                            "offset_s": 11.0,
                            "max_gap_s": 20.0,
                            "large_gaps": [],
                            "ad_hits": 1,
                            "ad_samples": ["t.me/sanaeteam"],
                            "duplicate_of": None,
                        }
                    ],
                    "samples": [{"ts": "03:02", "ref": "Hello", "tracks": {"5547465": "Привет"}}],
                }
            )
        ],
        "render_quotes_text": [
            render_quotes_text({"total": 1, "matches": ["tr:5585919 ep1 00:03 [0] Привет"]})
        ],
        "render_show_text": [
            render_show_text(
                {
                    "series_id": 43850,
                    "title": "Avatar",
                    "total_episodes": 20,
                    "sampled": False,
                    "authors_count": 1,
                    "authors": [
                        {
                            "type": "voiceEn",
                            "authors": "Дублированный",
                            "episodes_covered": 20,
                            "coverage_pct": 100.0,
                            "ranges": "1-20",
                            "qualities": {"tv": 20},
                            "max_height": 1080,
                            "sample_tids": {"1": 5825972},
                        }
                    ],
                }
            ),
            render_show_text(
                {
                    "series_id": 2336,
                    "episode_number": 1,
                    "total_translations": 1,
                    "group_totals": {"raw": 1},
                    "groups": {
                        "raw": [
                            {
                                "id": 1020303,
                                "q": "bd",
                                "h": 1080,
                                "dur": 1440,
                                "authors": None,
                                "watch_url": "https://smotret-anime.co/x",
                            }
                        ]
                    },
                    "aniskip": [
                        {"skip_type": "op", "start_formatted": "00:02", "end_formatted": "01:32"}
                    ],
                }
            ),
            render_show_text(
                {
                    "ids": {"anilist_id": 2001, "mal_id": 2001, "series_id": 2336},
                    "anime365": {
                        "titles": {"romaji": "TTGL"},
                        "type": "tv",
                        "year": 2007,
                        "total_episodes": 27,
                        "main_episodes_available": 27,
                        "episodes": [{"episode_number": 1, "watch_urls": {"subRu": "https://x"}}],
                    },
                    "studio_preference": {
                        "scope_key": "a365:2336",
                        "translation_type": "subRu",
                        "author_pattern": "Reanimedia",
                        "quality_type": "bd",
                    },
                    "episode_preferences": [
                        {
                            "scope_key": "a365:2336:ep:7",
                            "translation_type": "subRu",
                            "author_pattern": "HSTeam",
                        }
                    ],
                }
            ),
        ],
        "render_play_text": [
            render_play_text(
                {
                    "series_id": 2336,
                    "episode_number": 1,
                    "translation": {
                        "translation_id": 1020303,
                        "type": "raw",
                        "quality_type": "bd",
                        "height": 1080,
                        "duration_s": 1440.0,
                        "authors": None,
                        "watch_url": "https://smotret-anime.co/x",
                    },
                    "stream": {"streams": [{"height": 1080, "urls": ["https://x"]}]},
                    "playback": {
                        "player": "none",
                        "launched": False,
                        "start_time": "06:56.3",
                        "paused": True,
                        "pref_scope": "a365:2336",
                        "pref_fallback": {"dropped": ["quality"], "matched_count": 1},
                        "note": "seek note",
                    },
                }
            )
        ],
        "render_prefs_text": [
            render_prefs_text(
                {
                    "preferences": [
                        {
                            "scope_key": "a365:2336",
                            "translation_type": "subRu",
                            "author_pattern": "Reanimedia",
                            "quality_type": "bd",
                        }
                    ]
                }
            )
        ],
        "render_media_capture_text": [
            render_media_capture_text(
                {
                    "mode": "grid",
                    "series_id": 2336,
                    "episode_number": 1,
                    "translation_id": 1020303,
                    "start_time": "02:30",
                    "path": "/tmp/x.jpg",
                    "bytes": 12345,
                    "grid": {"cols": 5, "rows": 6, "frames": 30},
                    "timestamps": ["02:30.0", "02:30.5"],
                }
            ),
            render_media_capture_text(
                {
                    "series_id": 2336,
                    "episode_number": 1,
                    "translation_id": 1020303,
                    "start_time": "02:30",
                    "duration_sec": 10.0,
                    "path": "/tmp/x.mp3",
                    "bytes": 4321,
                }
            ),
        ],
        "render_sync_text": [
            render_sync_text(
                {
                    "dry_run": True,
                    "run_id": "r1",
                    "summary": {
                        "applied_or_planned": 2,
                        "unchanged": 10,
                        "conflicts": 1,
                        "unmapped_anilist": 0,
                        "unmapped_anime365": 1,
                    },
                    "actions": ["push_to_a365 al:1 s:2"],
                    "conflicts": [{"anilist_id": 3, "series_id": 4, "title": "Frieren"}],
                }
            )
        ],
        "render_update_text": [
            render_update_text(
                {
                    "dry_run": True,
                    "resolved": {"anilist_id": 2001, "series_id": 2336},
                    "delete": False,
                    "planned": {
                        "anilist": {"status": "COMPLETED", "progress": 27},
                        "anime365": {"status": "completed", "episodes": 27},
                    },
                }
            ),
            render_update_text(
                {
                    "resolved": {"anilist_id": 2001, "series_id": 2336},
                    "deleted": True,
                    "anilist": {"deleted": True},
                    "anime365": {"deleted": True},
                    "errors": {},
                }
            ),
            render_update_text(
                {
                    "batch": True,
                    "dry_run": False,
                    "total": 2,
                    "succeeded": 1,
                    "failed": 1,
                    "results": [
                        {
                            "ok": True,
                            "input": {"series_id": 2336},
                            "resolved": {"series_id": 2336},
                        },
                        {
                            "ok": False,
                            "input": {"series_id": 9999},
                            "errors": {"anime365": "404 not found"},
                        },
                    ],
                }
            ),
        ],
        "render_watch_stats_text": [
            render_watch_stats_text(
                {
                    "user": {"name": "u"},
                    "anime_statistics": {
                        "count": 10,
                        "episodes_watched": 120,
                        "hours_watched": 48.0,
                        "mean_score": 82.5,
                    },
                }
            )
        ],
        "render_plan_text": [
            render_plan_text(
                {
                    "matches_count": 1,
                    "candidates_inspected": 5,
                    "after_anilist_filters": 5,
                    "matches": [
                        {
                            "anilist_id": 2001,
                            "series_id": 2336,
                            "title": "TTGL",
                            "format": "TV",
                            "episodes_total": 27,
                            "has_bd": True,
                        }
                    ],
                }
            ),
            render_plan_text(
                {
                    "ongoing_pipeline": [
                        {
                            "series_id": 30071,
                            "title": "Dungeon Meshi",
                            "my_progress": 5,
                            "jp_aired_episode": 24,
                        }
                    ],
                    "recent_matching_drops": [],
                    "bd_ready_in_backlog": [{"series_id": 2336, "title": "TTGL"}],
                }
            ),
            render_plan_text(
                {
                    "total_missing_found": 1,
                    "returned": 1,
                    "missing_installments": [
                        {
                            "anilist_id": 4107,
                            "relation_type": "SEQUEL",
                            "title": "TTGL Movie",
                            "from_watched_title": "TTGL",
                        }
                    ],
                }
            ),
        ],
        "render_subs_index_text": [
            render_subs_index_text(
                {
                    "lang": "subEn",
                    "series_targeted": 1,
                    "episodes_indexed": 3,
                    "translations_indexed": 3,
                    "total_fts_docs": 10,
                    "total_fts_lines": 2000,
                }
            )
        ],
        "render_difficulty_text": [
            render_difficulty_text(
                {
                    "lang": "subJa",
                    "anki_connected": False,
                    "ranked_count": 1,
                    "ranked": [
                        {
                            "series_id": 2336,
                            "title": "TTGL",
                            "known_coverage_pct": None,
                            "chars_per_min": 210.5,
                            "unique_tokens": 420,
                        }
                    ],
                    "without_target_subs": [{"series_id": 999, "title": "NoSub"}],
                }
            )
        ],
        "render_anki_mine_text": [
            render_anki_mine_text(
                {"dry_run": True, "deck_name": "Mine", "timestamp": "00:10", "sentence": "hi"}
            )
        ],
        "render_index_refresh_text": [
            render_index_refresh_text(
                {
                    "catalog": {"total_indexed": 29979, "rows_upserted": 12},
                    "fribb": {"skipped": True, "total_rows": 42000},
                }
            )
        ],
        "render_moment_text": [
            render_moment_text(
                {
                    "moment_id": 248824,
                    "title": "Наратор",
                    "series_id": 21189,
                    "episode_number": 1,
                    "anilist_id": 110355,
                    "series_title": "Golden Kamuy 3rd Season",
                    "author": "Gridness",
                    "available_heights": [1080, 720, 360],
                    "page_url": "https://smotret-anime.co/moments/248824",
                    "thumbnail_url": "https://smotret-anime.co/moments/thumbnail/248824.320x180.jpg",
                }
            )
        ],
        "render_skill_text": [
            render_skill_text(
                {
                    "targets": [
                        {
                            "target": "agents",
                            "state": "installed",
                            "installed_version": "0.2.8",
                            "bundled_version": "0.2.8",
                            "path": "/tmp/SKILL.md",
                        }
                    ]
                }
            )
        ],
    }

    # Mechanical contract: EVERY render_*_text in cli_output.py must be tested here!
    exported_renderers = {
        name
        for name in dir(cli_output_mod)
        if name.startswith("render_") and name.endswith("_text")
    }
    assert set(rendered_by_name) == exported_renderers, (
        f"Untested text renderers: {sorted(exported_renderers - set(rendered_by_name))}"
    )

    for name, outputs in rendered_by_name.items():
        for rendered in outputs:
            assert rendered.strip(), f"{name} returned empty output"
            for line in rendered.splitlines():
                assert not line.lstrip().startswith("{"), (
                    f"{name} leaked raw JSON line:\n{rendered}"
                )
            assert "None" not in rendered, f"Stray None leaked in {name}:\n{rendered}"

    # Spot-check real key rendering on every critical renderer
    assert "Recent sync events:" in rendered_by_name["render_status_text"][0]
    assert (
        "update_anilist [al:101167/s:18982] DanMachi II -> CURRENT 7ep"
        in (rendered_by_name["render_status_text"][0])
    )
    assert "(TV 1999, ?ep)" in rendered_by_name["render_search_text"][0]
    assert (
        "al:153518 | Dungeon Meshi (Delicious in Dungeon) [CURRENT 1/24 ★0 avg=85]"
        in (rendered_by_name["render_lists_text"][0])
    )
    assert (
        "al:21 | ONE PIECE [CURRENT 0/? ★90 rep=1 avg=87]"
        in (rendered_by_name["render_lists_text"][0])
    )
    assert "s:30071 | Dungeon Meshi [watching 1ep ★8]" in rendered_by_name["render_lists_text"][1]
    assert (
        "s:30071 ep2 | Dungeon Meshi [watching] (today)"
        in (rendered_by_name["render_lists_text"][2])
    )
    assert (
        "[al:153518/s:30071] Dungeon Meshi [both_diff]"
        in (rendered_by_name["render_lists_text"][3])
    )
    assert "off=+11.0s" in rendered_by_name["render_subs_audit_text"][0]
    assert "ad: t.me/sanaeteam" in rendered_by_name["render_subs_audit_text"][0]
    assert "actions=2" in rendered_by_name["render_sync_text"][0]
    assert "[conflict] al:3 s:4 Frieren" in rendered_by_name["render_sync_text"][0]
    assert (
        "al:2001 s:2336 status=COMPLETED progress=27" in rendered_by_name["render_update_text"][0]
    )
    assert "action=delete" in rendered_by_name["render_update_text"][1]
    assert "s:9999 -> ERR: anime365=404 not found" in rendered_by_name["render_update_text"][2]
    assert "27ep" in rendered_by_name["render_plan_text"][0]
    assert "ep=5/24" in rendered_by_name["render_plan_text"][1]
    assert "[SEQUEL] TTGL Movie (from TTGL)" in rendered_by_name["render_plan_text"][2]
    assert "without_target_subs: 1" in rendered_by_name["render_difficulty_text"][0]
    assert (
        "catalog=29979 (+12 upserted) fribb=42000 (cached)"
        in rendered_by_name["render_index_refresh_text"][0]
    )
    assert "EpPref: a365:2336:ep:7" in rendered_by_name["render_show_text"][2]
    assert "timestamps: 02:30.0, 02:30.5" in rendered_by_name["render_media_capture_text"][0]
    assert (
        "pref_fallback=dropped:quality" in rendered_by_name["render_play_text"][0]
        and "heights: [1080]" in rendered_by_name["render_play_text"][0]
        and "at=06:56.3" in rendered_by_name["render_play_text"][0]
        and "paused=True" in rendered_by_name["render_play_text"][0]
        and "note: seek note" in rendered_by_name["render_play_text"][0]
    )


def test_versions_aligned_across_package_skill_and_lockfile() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pkg_ver = pyproject["project"]["version"]
    mod_ver = anime365_cli.__version__

    skill_text = (REPO_ROOT / "skills/anime365/SKILL.md").read_text(encoding="utf-8")
    m = re.search(r'^\s*version:\s*"([^"]+)"', skill_text, re.MULTILINE)
    assert m is not None, "Missing metadata.version in skills/anime365/SKILL.md"
    skill_ver = m.group(1)

    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    lock_ver = next(
        (p.get("version") for p in lock.get("package", []) if p.get("name") == "anime365-cli"),
        None,
    )
    assert pkg_ver == mod_ver == skill_ver == lock_ver


def test_db_sqlite_safety_invariants() -> None:
    db_src = (REPO_ROOT / "src/anime365_cli/db.py").read_text(encoding="utf-8")
    tree = ast.parse(db_src)

    # 1. Never use executescript() in db.py (implicit commit breaks migration atomicity).
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "executescript":
            raise AssertionError(f"Banned executescript() found in db.py line {node.lineno}")

    # 2. Every function executing PRAGMA journal_mode=WAL must set PRAGMA busy_timeout first.
    wal_re = re.compile(r"PRAGMA\s+journal_mode\s*=\s*WAL", re.IGNORECASE)
    busy_re = re.compile(r"PRAGMA\s+busy_timeout", re.IGNORECASE)
    checked = 0
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            seg = ast.get_source_segment(db_src, node) or ""
            m_wal = wal_re.search(seg)
            if m_wal:
                checked += 1
                m_busy = busy_re.search(seg)
                assert m_busy is not None and m_busy.start() < m_wal.start(), (
                    f"{node.name} must execute PRAGMA busy_timeout before PRAGMA journal_mode=WAL"
                )
    assert checked >= 1


def test_every_text_flag_command_has_text_renderer() -> None:
    cli_src = (REPO_ROOT / "src/anime365_cli/cli.py").read_text(encoding="utf-8")
    tree = ast.parse(cli_src)
    checked = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name.startswith("cmd_"):
            params = {a.arg for a in (*node.args.args, *node.args.kwonlyargs)}
            if "text" not in params:
                continue
            checked += 1
            rendered_calls = 0
            for call in ast.walk(node):
                if (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Name)
                    and call.func.id in {"_run_service", "emit"}
                ):
                    kw_map = {kw.arg: kw.value for kw in call.keywords if kw.arg}
                    if "text" in kw_map:
                        tr_val = kw_map.get("text_renderer")
                        assert tr_val is not None and not (
                            isinstance(tr_val, ast.Constant) and tr_val.value is None
                        ), f"{node.name} must pass non-None text_renderer= at line {call.lineno}"
                        rendered_calls += 1
            assert rendered_calls >= 1, f"{node.name} declares --text but never renders output"
    assert checked >= 20


def test_standalone_tid_commands_do_not_require_series_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def make_ctx() -> AppContext:
        cfg = Settings(data_dir=tmp_path, use_keyring=False, _anime365_token_override="")
        return AppContext(settings=cfg)

    monkeypatch.setattr(cli_mod, "_create_context", make_ctx)
    recorded: dict[str, dict[str, Any]] = {}

    def _make_stub(name: str) -> Any:
        async def _stub(self: Any, **kwargs: Any) -> dict[str, Any]:
            recorded[name] = kwargs
            return {
                "url": "https://cdn.example/v.mp4",
                "urls": ["https://cdn.example/v.mp4"],
                "translation_id": 101,
                "path": str(tmp_path / "x.out"),
                "bytes": 1,
            }

        return _stub

    for method in (
        "resolve_stream_or_play",
        "get_stream_url",
        "extract_audio_clip",
        "extract_frames",
        "get_episode_subtitles",
        "audit_episode_subtitles",
    ):
        monkeypatch.setattr(Anime365Service, method, _make_stub(method))

    cases = [
        (
            "resolve_stream_or_play",
            ["play", "--tid", "101", "--at", "06:56.3", "--pause"],
            "translation_id",
            101,
        ),
        ("get_stream_url", ["stream-url", "--tid", "101"], "translation_id", 101),
        ("extract_audio_clip", ["clip", "--tid", "101"], "translation_id", 101),
        ("extract_frames", ["frames", "--tid", "101"], "translation_id", 101),
        ("get_episode_subtitles", ["subs", "get", "--tid", "101"], "translation_id", 101),
        ("audit_episode_subtitles", ["subs", "audit", "--tids", "101"], "translation_ids", [101]),
    ]
    for method, argv, tid_key, expected_tid in cases:
        res = runner.invoke(cli_mod.app, argv)
        assert res.exit_code == 0, f"Standalone --tid failed for {argv}: {res.stderr}"
        kw = recorded[method]
        assert kw[tid_key] == expected_tid
        assert kw["episode_number"] is None
        assert kw.get("series_id") is None and kw.get("query") is None
    assert recorded["resolve_stream_or_play"]["start_time"] == "06:56.3"
    assert recorded["resolve_stream_or_play"]["paused"] is True


def test_play_invalid_at_exits_usage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def make_ctx() -> AppContext:
        cfg = Settings(
            data_dir=tmp_path,
            use_keyring=False,
            _anime365_token_override="",
            _anilist_token_override="",
        )
        return AppContext(settings=cfg)

    monkeypatch.setattr(cli_mod, "_create_context", make_ctx)
    # Must fail fast with EXIT_USAGE=2 (zero resolver/network calls), even when input
    # contains "not found" and target is a non---tid title query.
    for argv in (
        ["play", "--tid", "101", "--at", "not-a-timestamp"],
        ["play", "Nonexistent Anime Title", "--at", "not found"],
        ["frames", "Nonexistent Anime Title", "--at", "not found"],
        ["clip", "Nonexistent Anime Title", "--at", "not found"],
    ):
        res = runner.invoke(cli_mod.app, argv)
        assert res.exit_code == 2, f"{argv} exited {res.exit_code}: {res.stderr}"
        err = json.loads(res.stderr)
        assert err["error"]["code"] == "validation_error"


def test_skill_md_commands_flags_and_shapes_match_cli() -> None:
    r_schema = runner.invoke(cli_mod.app, ["schema"])
    assert r_schema.exit_code == 0, r_schema.stderr
    schema = json.loads(r_schema.stdout)

    cmd_opts: dict[str, set[str]] = {}
    for entry in schema["commands"]:
        opts: set[str] = {"--help"}
        for p in entry["params"]:
            opts.update(p.get("opts") or [])
        cmd_opts[entry["command"]] = opts

    root = typer.main.get_command(cli_mod.app)
    group_subcommands: dict[str, set[str]] = {}
    for name, sub in getattr(root, "commands", {}).items():
        if hasattr(sub, "commands") and isinstance(sub.commands, dict):
            group_subcommands[name] = set(sub.commands.keys())

    skill_text = (REPO_ROOT / "skills/anime365/SKILL.md").read_text(encoding="utf-8")

    # Collect inline `anime365 ...` snippets AND fenced shell recipe commands.
    snippets: list[str] = list(re.findall(r"`(anime365 [^`]+)`", skill_text))
    for block in re.findall(r"```sh\n(.*?)```", skill_text, re.DOTALL):
        joined = re.sub(r"\\\n\s*", " ", block)
        for line in joined.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            for seg in re.split(r"\s*&&\s*", line):
                seg = re.split(r"\s+\|\s+", seg, maxsplit=1)[0].strip()
                if seg.startswith("anime365 "):
                    snippets.append(seg)

    checked_cmds = 0
    for snippet in snippets:
        if "<cmd>" in snippet:
            continue
        cleaned = snippet.replace("\\|", "|")
        # Normalize pipe-separated flag alternatives (`--all | --path-only` -> `--all|--path-only`).
        cleaned = re.sub(r"\s+\|\s+(?=-)", "|", cleaned)
        cleaned = re.sub(r"[\[\]]", " ", cleaned)
        cleaned = re.split(r"\s+\|\s+(?=jq|python|head|tail|grep)", cleaned, maxsplit=1)[0]
        tokens = shlex.split(cleaned)
        if len(tokens) < 2 or tokens[0] != "anime365":
            continue

        # Expand single-token or pipe-separated subcommand shorthands (`get|delete`, `a | b`).
        resolved_cmds: list[str] = []
        rest_start = 2
        if tokens[1] in group_subcommands:
            subs_valid = group_subcommands[tokens[1]]
            sub_names: list[str] = []
            idx = 2
            while idx < len(tokens):
                tok = tokens[idx]
                if tok == "|":
                    idx += 1
                    continue
                parts = [p for p in tok.split("|") if p]
                if parts and all(p in subs_valid for p in parts):
                    sub_names.extend(parts)
                    idx += 1
                    if idx < len(tokens) and tokens[idx] == "|":
                        continue
                    break
                break
            assert sub_names, (
                f"Unknown subcommand for group `anime365 {tokens[1]}` in SKILL.md: {snippet!r} "
                f"(valid: {sorted(subs_valid)})"
            )
            resolved_cmds = [f"{tokens[1]} {s}" for s in sub_names]
            rest_start = idx
        elif tokens[1] in cmd_opts:
            resolved_cmds = [tokens[1]]
            rest_start = 2
        else:
            raise AssertionError(f"Unknown CLI command in SKILL.md: {snippet!r}")

        checked_cmds += 1
        flag_tokens: list[str] = []
        for tok in tokens[rest_start:]:
            for part in tok.split("|"):
                if part.startswith("-") and not part.startswith("--<") and part != "-":
                    flag_tokens.append(part)
        for cmd_name in resolved_cmds:
            valid_opts = cmd_opts[cmd_name]
            for flag in flag_tokens:
                assert flag in valid_opts, (
                    f"Unknown flag {flag!r} for `anime365 {cmd_name}` in SKILL.md: {snippet!r} "
                    f"(valid: {sorted(valid_opts)})"
                )
    assert checked_cmds >= 25

    # 2. Verify Output JSON Shapes documents all primary commands and key fields.
    shapes_section = skill_text.split("## Output JSON Shapes", 1)[1].split(
        "## Operational Rules", 1
    )[0]
    for required_doc in (
        "`search`:",
        "`show` (profile):",
        "`show --ep N`:",
        "`show --coverage`:",
        "`play`:",
        "`stream-url --json`:",
        "`moment`:",
        "`prefs list`:",
        "`subs get`:",
        "`subs audit`:",
        "`subs quotes`:",
        "`lists`:",
        "`frames` / `clip`:",
    ):
        assert required_doc in shapes_section, (
            f"Missing {required_doc} in SKILL.md Output JSON Shapes"
        )
    for key in (
        "available_heights",
        "duration_s",
        "dur?",
        "anime365?:",
        "pref_scope?",
        "start_time?",
        "paused?",
        "note?",
        "offset_s",
    ):
        assert key in shapes_section, f"Missing key {key!r} in SKILL.md Output JSON Shapes"
    assert "--pretty" not in skill_text, "SKILL.md should steer agents to --text, not --pretty"
