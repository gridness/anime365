# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""End-to-end tests for CLI auth flows (Anime365 email/password, token/JSON, AniList)."""

from __future__ import annotations

import argparse
from pathlib import Path

import httpx
import pytest
import respx

from anime365_mcp.anilist_client import ANILIST_ENDPOINT
from anime365_mcp.cli import _cmd_auth_anilist, _cmd_auth_anime365, _extract_pasted_token
from anime365_mcp.config import Settings


class MemorySettings(Settings):
    """Settings subclass backed by in-memory secret dict instead of OS Keychain."""

    def __init__(self, tmp_path: Path) -> None:
        super().__init__(
            data_dir=tmp_path,
            anime365_mirrors=("https://smotret-anime.app/api",),
            use_keyring=False,
        )
        self.saved_secrets: dict[str, str] = {}

    def set_anime365_token(self, token: str) -> str:
        clean = token.strip()
        self._anime365_token_override = clean
        self.saved_secrets["anime365"] = clean
        return "memory-keyring"

    def set_anilist_token(self, token: str) -> str:
        clean = token.strip()
        self._anilist_token_override = clean
        self.saved_secrets["anilist"] = clean
        return "memory-keyring"


def test_extract_pasted_token_handles_raw_and_json() -> None:
    assert _extract_pasted_token("  abc123  ") == "abc123"
    assert _extract_pasted_token('"abc123"') == "abc123"
    assert _extract_pasted_token('{"data": {"access_token": "tok_from_json"}}') == "tok_from_json"
    assert _extract_pasted_token('{"access_token": "flat_tok"}') == "flat_tok"


@pytest.mark.asyncio
@respx.mock
async def test_auth_anime365_email_and_password(tmp_path: Path) -> None:
    cfg = MemorySettings(tmp_path)

    login_route = respx.get("https://smotret-anime.app/api/login").mock(
        return_value=httpx.Response(200, json={"data": {"access_token": "fresh_tok_42"}})
    )
    me_route = respx.get("https://smotret-anime.app/api/me").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "id": 12345,
                    "name": "gridness",
                    "isLogined": True,
                    "isPremium": True,
                    "premiumUntil": "2027-01-01",
                }
            },
        )
    )

    args = argparse.Namespace(
        logout=False,
        token=None,
        email="user@example.com",
        password="secret-password",
    )
    rc = await _cmd_auth_anime365(args, settings=cfg)
    assert rc == 0
    assert cfg.saved_secrets["anime365"] == "fresh_tok_42"
    assert login_route.called
    assert me_route.called
    assert "access_token=fresh_tok_42" in str(me_route.calls[0].request.url)


@pytest.mark.asyncio
@respx.mock
async def test_auth_anime365_interactive_email_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = MemorySettings(tmp_path)
    answers = iter(["1", "user@example.com"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
    monkeypatch.setattr("getpass.getpass", lambda _prompt="": "my-pass")

    respx.get("https://smotret-anime.app/api/login").mock(
        return_value=httpx.Response(200, json={"data": {"access_token": "interactive_tok"}})
    )
    respx.get("https://smotret-anime.app/api/me").mock(
        return_value=httpx.Response(
            200,
            json={"data": {"id": 9, "name": "alice", "isLogined": True, "isPremium": False}},
        )
    )

    args = argparse.Namespace(logout=False, token=None, email=None, password=None)
    rc = await _cmd_auth_anime365(args, settings=cfg)
    assert rc == 0
    assert cfg.saved_secrets["anime365"] == "interactive_tok"


@pytest.mark.asyncio
@respx.mock
async def test_auth_anime365_token_json_and_rejects_guest(tmp_path: Path) -> None:
    cfg = MemorySettings(tmp_path)
    respx.get("https://smotret-anime.app/api/me").mock(
        return_value=httpx.Response(
            200,
            json={"data": {"isLogined": False, "isPremium": False}},
        )
    )

    args = argparse.Namespace(
        logout=False,
        token='{"data":{"access_token":"bad_tok"}}',
        email=None,
        password=None,
    )
    rc = await _cmd_auth_anime365(args, settings=cfg)
    assert rc == 1
    assert "anime365" not in cfg.saved_secrets


@pytest.mark.asyncio
@respx.mock
async def test_auth_anilist_token_saves_viewer_and_username(tmp_path: Path) -> None:
    cfg = MemorySettings(tmp_path)
    respx.post(ANILIST_ENDPOINT).mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "Viewer": {
                        "id": 77,
                        "name": "gridness",
                        "siteUrl": "https://anilist.co/user/gridness",
                        "mediaListOptions": {"scoreFormat": "POINT_100"},
                    }
                }
            },
        )
    )

    args = argparse.Namespace(
        logout=False,
        username=None,
        token="test-anilist-jwt",
        client_id=None,
        oauth=False,
    )
    rc = await _cmd_auth_anilist(args, settings=cfg)
    assert rc == 0
    assert cfg.saved_secrets["anilist"] == "test-anilist-jwt"
    assert cfg.get_anilist_username() == "gridness"
