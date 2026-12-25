# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""Tests for cross-invocation SQLite meta persistence and platformdirs layout."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from anime365_cli.anilist_client import ANILIST_ENDPOINT
from anime365_cli.config import Settings
from anime365_cli.runtime import AppContext


def test_platformdirs_defaults_use_anime365_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANIME365_DATA_DIR", raising=False)
    monkeypatch.delenv("ANIME365_CACHE_DIR", raising=False)
    monkeypatch.delenv("ANIME365_LOG_DIR", raising=False)
    cfg = Settings(use_keyring=False)
    assert cfg.data_dir.name == "anime365"
    assert cfg.cache_dir.name == "anime365"
    assert "anime365" in cfg.log_dir.parts
    assert "anime365-mcp" not in str(cfg.data_dir)
    assert "anime365-mcp" not in str(cfg.cache_dir)
    assert "anime365-mcp" not in str(cfg.log_dir)
    assert cfg.subs_dir == cfg.cache_dir / "subtitles"
    assert cfg.clips_dir == cfg.cache_dir / "clips"
    assert cfg.daemon_log_path == cfg.log_dir / "sync-daemon.log"


@pytest.mark.asyncio
@respx.mock
async def test_meta_state_persists_viewer_ratelimit_and_mirror_across_processes(
    tmp_path: Path,
) -> None:
    viewer_calls = 0

    def al_responder(request: httpx.Request) -> httpx.Response:
        nonlocal viewer_calls
        viewer_calls += 1
        return httpx.Response(
            200,
            headers={
                "X-RateLimit-Limit": "30",
                "X-RateLimit-Remaining": "24",
                "X-RateLimit-Reset": "1899999999",
            },
            json={"data": {"Viewer": {"id": 42, "name": "gridness"}}},
        )

    respx.post(ANILIST_ENDPOINT).mock(side_effect=al_responder)
    respx.get("https://bad-mirror.example/api/series").mock(
        side_effect=httpx.ConnectError("mirror down")
    )
    respx.get("https://good-mirror.example/api/series").mock(
        return_value=httpx.Response(200, json={"data": []})
    )

    mirrors = ("https://bad-mirror.example/api", "https://good-mirror.example/api")

    # Process 1: hits AniList Viewer + rate limit headers, and fails over Anime365 mirror.
    cfg1 = Settings(
        data_dir=tmp_path,
        use_keyring=False,
        anime365_mirrors=mirrors,
        _anilist_token_override="secret-jwt-do-not-store",
    )
    ctx1 = AppContext(settings=cfg1)
    try:
        await ctx1.ensure_ready()
        v1 = await ctx1.anilist.get_viewer()
        assert v1["name"] == "gridness"
        assert viewer_calls == 1

        await ctx1.a365.search_series(query="Frieren")
        assert ctx1.a365.active_api_url == "https://good-mirror.example/api"

        # Ensure raw JWT is NEVER persisted in SQLite meta!
        cached_viewer = await ctx1.store.get_meta("anilist_viewer_cache")
        assert cached_viewer is not None
        assert "secret-jwt-do-not-store" not in cached_viewer
    finally:
        await ctx1.aclose()

    # Process 2: fresh AppContext hydrates rate limit, viewer cache (0 network calls!), and mirror.
    cfg2 = Settings(
        data_dir=tmp_path,
        use_keyring=False,
        anime365_mirrors=mirrors,
        _anilist_token_override="secret-jwt-do-not-store",
    )
    ctx2 = AppContext(settings=cfg2)
    try:
        await ctx2.ensure_ready()
        assert ctx2.a365.active_api_url == "https://good-mirror.example/api"
        rl = ctx2.anilist.rate_limit_status()
        assert rl["limit_per_min"] == 30
        assert rl["remaining"] == 24

        v2 = await ctx2.anilist.get_viewer()
        assert v2["id"] == 42 and v2["name"] == "gridness"
        assert viewer_calls == 1  # Hydrated from SQLite meta, zero extra GraphQL calls!
    finally:
        await ctx2.aclose()
