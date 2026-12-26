# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""Real-payload contract tests, `subs audit` tests, and full Typer CLI surface smoke tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest
import typer.main
from typer.testing import CliRunner

import anime365_cli.cli as cli_mod
from anime365_cli.anime365_client import Episode, Series, Translation
from anime365_cli.config import Settings
from anime365_cli.db import Store, search_quotes_sync
from anime365_cli.runtime import AppContext
from anime365_cli.subtitles import _detect_duplicate_tracks, analyze_raw_subtitle_metrics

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
