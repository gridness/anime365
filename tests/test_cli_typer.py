# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""Tests for the Typer CLI surface, JSON stdout, structured stderr, exit codes, and offline FTS5."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from anime365_cli import __version__
from anime365_cli import cli as cli_mod
from anime365_cli.anilist_client import AniListError
from anime365_cli.config import Settings
from anime365_cli.db import Store
from anime365_cli.runtime import AppContext

runner = CliRunner()


def test_version_help_and_schema() -> None:
    ver = runner.invoke(cli_mod.app, ["--version"])
    assert ver.exit_code == 0
    assert ver.stdout.strip() == f"anime365 {__version__}"

    hlp = runner.invoke(cli_mod.app, ["--help"])
    assert hlp.exit_code == 0
    assert "\x1b[" not in hlp.stdout
    for cmd in ("search", "show", "play", "stream-url", "lists", "sync", "subs", "skill", "schema"):
        assert cmd in hlp.stdout

    sch = runner.invoke(cli_mod.app, ["schema"])
    assert sch.exit_code == 0
    data = json.loads(sch.stdout)
    assert data["cli"] == "anime365"
    assert data["version"] == __version__
    assert "exit_codes" in data
    cmd_names = {c["command"] for c in data["commands"]}
    assert {"search", "show", "play", "stream-url", "subs get", "subs quotes", "skill install"} <= (
        cmd_names
    )

    one = runner.invoke(cli_mod.app, ["schema", "--command", "subs get"])
    assert one.exit_code == 0
    one_data = json.loads(one.stdout)
    assert len(one_data["commands"]) == 1
    assert one_data["commands"][0]["command"] == "subs get"

    bad = runner.invoke(cli_mod.app, ["schema", "--command", "nonexistent"])
    assert bad.exit_code == 3
    err = json.loads(bad.stderr)
    assert err["ok"] is False and err["error"]["code"] == "not_found"


def test_status_prefs_and_semantic_error_exit_codes(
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

    st = runner.invoke(cli_mod.app, ["status"])
    assert st.exit_code == 0
    st_json = json.loads(st.stdout)
    assert st_json["version"] == __version__
    assert st_json["paths"]["data_dir"] == str(tmp_path)

    st_txt = runner.invoke(cli_mod.app, ["status", "--text"])
    assert st_txt.exit_code == 0
    assert f"anime365 {__version__}" in st_txt.stdout
    assert "AniList:" in st_txt.stdout

    # Validation error -> exit code 2 + structured JSON stderr
    bad_scope = runner.invoke(cli_mod.app, ["prefs", "set", "badscope", "--type", "subRu"])
    assert bad_scope.exit_code == 2
    err2 = json.loads(bad_scope.stderr)
    assert err2["ok"] is False and err2["error"]["code"] == "validation_error"

    # Missing identifier on `show` -> exit code 2
    bad_show = runner.invoke(cli_mod.app, ["show"])
    assert bad_show.exit_code == 2

    # Auth error -> exit code 4
    async def fail_auth(_: Any) -> Any:
        raise AniListError("Unauthorized", status_code=401)

    # Rate limit -> exit code 5
    async def fail_rate(_: Any) -> Any:
        raise AniListError("Rate limited", status_code=429, transient=True)

    from anime365_cli.service import Anime365Service

    monkeypatch.setattr(Anime365Service, "search_anime", lambda self, **kw: fail_auth(kw))
    r4 = runner.invoke(cli_mod.app, ["search", "Frieren"])
    assert r4.exit_code == 4
    assert json.loads(r4.stderr)["error"]["code"] == "auth_required"

    monkeypatch.setattr(Anime365Service, "search_anime", lambda self, **kw: fail_rate(kw))
    r5 = runner.invoke(cli_mod.app, ["search", "Frieren"])
    assert r5.exit_code == 5
    assert json.loads(r5.stderr)["error"]["code"] == "rate_limit"


def test_stream_url_sync_flags_and_notes_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from anime365_cli.service import Anime365Service

    def make_ctx() -> AppContext:
        cfg = Settings(data_dir=tmp_path, use_keyring=False)
        return AppContext(settings=cfg)

    monkeypatch.setattr(cli_mod, "_create_context", make_ctx)

    async def fake_stream_url(self: Any, **kw: Any) -> dict[str, Any]:
        return {
            "translation_id": 77,
            "height": 360 if kw.get("lowest") else 1080,
            "quality_type": "tv",
            "multipart": False,
            "url": "https://cdn.example/video-360.mp4?sig=abc",
            "urls": ["https://cdn.example/video-360.mp4?sig=abc"],
        }

    sync_calls: list[dict[str, Any]] = []

    async def fake_sync(self: Any, **kw: Any) -> dict[str, Any]:
        sync_calls.append(kw)
        return {
            "run_id": "r1",
            "dry_run": kw["dry_run"],
            "summary": {"total_actions": 0},
            "catalog_refresh": {"catalog": {"total_indexed": 100}} if kw["refresh_index"] else None,
        }

    captured_notes: list[str | None] = []
    captured_seq: list[bool] = []

    async def fake_update(self: Any, **kw: Any) -> dict[str, Any]:
        captured_notes.append(kw.get("notes"))
        captured_seq.append(bool(kw.get("sequential_progress", True)))
        return {
            "dry_run": kw.get("dry_run"),
            "notes": kw.get("notes"),
            "resolved": {"anilist_id": 21, "series_id": 8762},
            "anilist": {"status": "CURRENT", "progress": kw.get("progress") or 10},
            "anilist_progress_steps": [9, 10] if kw.get("sequential_progress", True) else [],
        }

    monkeypatch.setattr(Anime365Service, "get_stream_url", fake_stream_url)
    monkeypatch.setattr(Anime365Service, "sync_lists", fake_sync)
    monkeypatch.setattr(Anime365Service, "update_watch_progress", fake_update)

    # stream-url default prints bare URL (zero JSON wrapper!)
    bare = runner.invoke(cli_mod.app, ["stream-url", "--a365", "571", "--ep", "4", "--lowest"])
    assert bare.exit_code == 0
    assert bare.stdout == "https://cdn.example/video-360.mp4?sig=abc\n"

    # stream-url --json emits metadata dict
    as_json = runner.invoke(
        cli_mod.app, ["stream-url", "--a365", "571", "--ep", "4", "--lowest", "--json"]
    )
    assert as_json.exit_code == 0
    assert json.loads(as_json.stdout)["height"] == 360

    # sync defaults to dry_run=True; --refresh-index stays valid JSON!
    s_default = runner.invoke(cli_mod.app, ["sync", "--refresh-index"])
    assert s_default.exit_code == 0
    parsed = json.loads(s_default.stdout)
    assert parsed["dry_run"] is True
    assert parsed["catalog_refresh"]["catalog"]["total_indexed"] == 100

    # sync --apply passes dry_run=False
    s_apply = runner.invoke(cli_mod.app, ["sync", "--apply"])
    assert s_apply.exit_code == 0
    assert json.loads(s_apply.stdout)["dry_run"] is False
    assert sync_calls[-1]["dry_run"] is False

    # update --notes-file - reads stdin cleanly and defaults to --sequential
    upd = runner.invoke(
        cli_mod.app,
        ["update", "--a365", "571", "--notes-file", "-", "--dry-run"],
        input="Great arc!\n",
    )
    assert upd.exit_code == 0
    assert captured_notes[-1] == "Great arc!\n"
    assert captured_seq[-1] is True

    # update --no-sequential passes sequential_progress=False; --text renders steps=9->10
    upd_text = runner.invoke(
        cli_mod.app,
        ["update", "--al", "21", "--progress", "10", "--text"],
    )
    assert upd_text.exit_code == 0
    assert "steps=9->10" in upd_text.stdout
    assert captured_seq[-1] is True

    upd_noseq = runner.invoke(
        cli_mod.app,
        ["update", "--al", "21", "--progress", "10", "--no-sequential", "--text"],
    )
    assert upd_noseq.exit_code == 0
    assert "steps=" not in upd_noseq.stdout
    assert captured_seq[-1] is False

    # sync --no-sequential forwards sequential_progress=False
    s_noseq = runner.invoke(cli_mod.app, ["sync", "--no-sequential"])
    assert s_noseq.exit_code == 0
    assert sync_calls[-1]["sequential_progress"] is False


@pytest.mark.asyncio
async def test_offline_subs_quotes_fast_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(tmp_path / "state.db")
    await store.open()
    await store.upsert_series_batch(
        [{"series_id": 571, "anilist_id": 6702, "mal_id": 6702, "title_romaji": "FAIRY TAIL"}]
    )
    await store.upsert_subtitle_doc(
        translation_id=41302,
        series_id=571,
        anilist_id=6702,
        episode_id=4130,
        episode_int=3,
        lang="subEn",
        quality_type="tv",
        authors="Crunchyroll",
        duration_ms=1_400_000,
        raw_path=None,
        lines=[
            {
                "start_ms": 739_000,
                "end_ms": 742_000,
                "style": "Default",
                "text": "All right! I'm all fired up!",
            }
        ],
    )
    await store.close()

    monkeypatch.setenv("ANIME365_DATA_DIR", str(tmp_path))
    res = runner.invoke(cli_mod.app, ["subs", "quotes", '"fired up"', "--a365", "571"])
    assert res.exit_code == 0
    payload = json.loads(res.stdout)
    assert payload["total"] == 1
    assert payload["series"]["571"]["title"] == "FAIRY TAIL"
    assert "tr:41302 ep3 12:19 [0]" in payload["matches"][0]
