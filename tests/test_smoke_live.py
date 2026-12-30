# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""Read-only live API and local tool smoke checks (run via `just smoke`)."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from pathlib import Path
from urllib.parse import quote as url_quote

import pytest
from typer.testing import CliRunner

import anime365_cli.cli as cli_mod
from anime365_cli.anilist_client import MEDIA_LIST_SINGLE_QUERY, AniListClient, AniListError
from anime365_cli.config import Settings, default_data_dir
from anime365_cli.db import search_quotes_sync

pytestmark = pytest.mark.live
runner = CliRunner()


def test_live_dungeon_meshi_full_scan_has_no_1000_row_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANIME365_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ANIME365_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("ANIME365_NO_KEYRING", "1")
    res = runner.invoke(
        cli_mod.app,
        ["show", "--a365", "30071", "--coverage", "--type", "subRu", "--full-scan"],
    )
    assert res.exit_code == 0, res.stderr
    data = json.loads(res.stdout)
    assert data["total_episodes"] == 24
    assert data["sampled"] is False
    anilibria = next(
        (a for a in data["authors"] if "anilibria" in (a.get("authors") or "").lower()),
        None,
    )
    assert anilibria is not None, "Expected AniLibria in Dungeon Meshi subRu coverage"
    assert anilibria["episodes_covered"] == 24


def test_live_one_piece_php_sparse_dicts_parse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANIME365_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ANIME365_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("ANIME365_NO_KEYRING", "1")
    res = runner.invoke(
        cli_mod.app,
        ["show", "--a365", "8762", "--coverage", "--type", "subRu"],
    )
    assert res.exit_code == 0, res.stderr
    data = json.loads(res.stdout)
    assert data["total_episodes"] > 1000
    assert len(data["authors"]) >= 5


def test_live_subs_audit_dungeon_meshi_ep1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANIME365_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ANIME365_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("ANIME365_NO_KEYRING", "1")
    res = runner.invoke(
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
            "--max-tracks",
            "3",
            "--samples",
            "3",
        ],
    )
    assert res.exit_code == 0, res.stderr
    data = json.loads(res.stdout)
    assert data["series_id"] == 30071
    ok_tracks = [t for t in data["tracks"] if t["status"] == "ok"]
    assert len(ok_tracks) >= 1
    assert any(t["dialogue_lines"] > 50 for t in ok_tracks)
    assert all("offset_s" in t for t in ok_tracks)
    assert len(data["samples"]) >= 1
    assert all("BBBBBB" not in (s.get("ref") or "") for s in data["samples"])


def test_live_moment_248824(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANIME365_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ANIME365_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("ANIME365_NO_KEYRING", "1")
    res = runner.invoke(
        cli_mod.app,
        ["moment", "https://smotret-anime.org/moments/248824"],
    )
    assert res.exit_code == 0, res.stderr
    data = json.loads(res.stdout)
    assert data["moment_id"] == 248824
    assert data["series_id"] == 21189
    assert data["episode_number"] == 1
    assert data["available_heights"]
    assert "streams" not in data


@pytest.mark.asyncio
async def test_live_anilist_public_search_and_stats_graphql_valid(tmp_path: Path) -> None:
    cfg = Settings(data_dir=tmp_path, use_keyring=False, _anilist_token_override="")
    client = AniListClient(cfg)
    try:
        search = await client.search_media(search="Frieren", per_page=3)
        assert search["media"]
        # Validate USER_STATS_QUERY schema against live AniList GraphQL (no enum/field error).
        try:
            await client.get_user_statistics(user_name="__anime365_cli_schema_probe_nonexistent__")
        except AniListError as exc:
            msg = str(exc).lower()
            assert "cannot query field" not in msg and "expected type" not in msg
        # Validate exact MEDIA_LIST_SINGLE_QUERY schema against live AniList GraphQL.
        try:
            await client.execute(MEDIA_LIST_SINGLE_QUERY, {"userId": 1, "mediaId": 21})
        except AniListError as exc:
            msg = str(exc).lower()
            assert "cannot query field" not in msg and "expected type" not in msg
    finally:
        await client.aclose()


def test_live_local_media_tools_and_user_db_copy_integrity(tmp_path: Path) -> None:
    if shutil.which("ffmpeg"):
        out = subprocess.run(
            ["ffmpeg", "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        assert " fps " in out.stdout
        assert " tile " in out.stdout
        assert " scale " in out.stdout

    iina_bin = shutil.which("iina-cli") or (
        "/Applications/IINA.app/Contents/MacOS/iina-cli"
        if Path("/Applications/IINA.app/Contents/MacOS/iina-cli").is_file()
        else None
    )
    if iina_bin:
        out = subprocess.run(
            [iina_bin, "--help"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        assert out.returncode == 0
        assert "--mpv-*" in out.stdout
        assert "resume-playback" in out.stdout

    if shutil.which("mpv"):
        out = subprocess.run(
            ["mpv", "--list-options"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        assert out.returncode == 0
        assert "--start" in out.stdout
        assert "--pause" in out.stdout
        assert "--resume-playback" in out.stdout

    real_db = default_data_dir() / "state.db"
    if real_db.is_file():
        copy_db = tmp_path / "state_copy.db"
        # Use SQLite online backup API on percent-encoded read-only URI for WAL-safe copying.
        encoded = url_quote(str(real_db.resolve()), safe="/\\:")
        src = sqlite3.connect(f"file:{encoded}?mode=ro", uri=True)
        dst = sqlite3.connect(copy_db)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()

        conn = sqlite3.connect(copy_db)
        try:
            assert conn.execute("PRAGMA integrity_check;").fetchall() == [("ok",)]
            assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []
            ver = int(conn.execute("PRAGMA user_version;").fetchone()[0])
            assert ver >= 1
        finally:
            conn.close()

        q = search_quotes_sync(copy_db, "the", limit=3)
        assert "total" in q
