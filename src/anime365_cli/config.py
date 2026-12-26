# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""Configuration, Apple/OS-native platformdirs paths, and Keychain/env secrets."""

from __future__ import annotations

import base64
import json
import os
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import keyring
from keyring.errors import KeyringError
from platformdirs import user_cache_dir, user_data_dir, user_log_dir

from anime365_cli import __version__

APP_NAME = "anime365"
DEFAULT_ANIME365_APP_ID = "app-4c9306f4ea1658d12d8db70c"
DEFAULT_ANILIST_CLIENT_ID = "61515"
DEFAULT_ANILIST_REDIRECT_URI = "http://127.0.0.1:47365/callback"
DEFAULT_ANIME365_MIRRORS: tuple[str, ...] = (
    "https://smotret-anime.app/api",
    "https://smotret-anime.co/api",
    "https://smotret-anime.org/api",
    "https://smotret-anime.online/api",
)
DEFAULT_ANKICONNECT_URL = "http://127.0.0.1:8765"
KEYRING_SERVICE = "anime365"
KEYRING_ANIME365_TOKEN = "anime365_access_token"
KEYRING_ANILIST_TOKEN = "anilist_access_token"


def _parse_mirrors(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return DEFAULT_ANIME365_MIRRORS
    parts = [item.strip().rstrip("/") for item in raw.split(",") if item.strip()]
    normalized: list[str] = []
    for part in parts:
        if not part.endswith("/api"):
            part = f"{part}/api"
        normalized.append(part)
    return tuple(normalized) or DEFAULT_ANIME365_MIRRORS


def inspect_jwt_expiry(token: str | None) -> dict[str, Any]:
    """Decode JWT exp claim without signature verification for renewal warnings."""
    if not token:
        return {"present": False}
    parts = token.split(".")
    if len(parts) < 2:
        return {"present": True, "format": "opaque"}
    payload_b64 = parts[1]
    padding = "=" * (-len(payload_b64) % 4)
    try:
        raw = base64.urlsafe_b64decode(payload_b64 + padding)
        claims = json.loads(raw.decode("utf-8"))
    except Exception:
        return {"present": True, "format": "opaque"}

    exp = claims.get("exp")
    if not isinstance(exp, (int, float)):
        return {"present": True, "format": "jwt", "expires_at": None}

    now = time.time()
    seconds_left = int(exp - now)
    days_left = round(seconds_left / 86400, 1)
    return {
        "present": True,
        "format": "jwt",
        "expires_at": datetime.fromtimestamp(exp, tz=UTC).isoformat(),
        "days_remaining": days_left,
        "expired": seconds_left <= 0,
        "expiring_soon": 0 < seconds_left <= 14 * 86400,
    }


def default_data_dir() -> Path:
    env_dir = os.environ.get("ANIME365_DATA_DIR")
    return Path(env_dir).expanduser() if env_dir else Path(user_data_dir(APP_NAME))


def default_cache_dir() -> Path:
    env_dir = os.environ.get("ANIME365_CACHE_DIR")
    return Path(env_dir).expanduser() if env_dir else Path(user_cache_dir(APP_NAME))


def default_log_dir() -> Path:
    env_dir = os.environ.get("ANIME365_LOG_DIR")
    return Path(env_dir).expanduser() if env_dir else Path(user_log_dir(APP_NAME))


@dataclass(slots=True)
class Settings:
    """Runtime settings with platformdirs paths and OS Keychain / env secret resolution."""

    data_dir: Path | None = None
    cache_dir: Path | None = None
    log_dir: Path | None = None
    anime365_app_id: str = field(
        default_factory=lambda: os.environ.get("ANIME365_APP_ID") or DEFAULT_ANIME365_APP_ID
    )
    anime365_mirrors: tuple[str, ...] = field(
        default_factory=lambda: _parse_mirrors(os.environ.get("ANIME365_MIRRORS"))
    )
    anilist_client_id: str = field(
        default_factory=lambda: os.environ.get("ANILIST_CLIENT_ID") or DEFAULT_ANILIST_CLIENT_ID
    )
    anilist_redirect_uri: str = field(
        default_factory=lambda: (
            os.environ.get("ANILIST_REDIRECT_URI") or DEFAULT_ANILIST_REDIRECT_URI
        )
    )
    ankiconnect_url: str = field(
        default_factory=lambda: os.environ.get("ANKICONNECT_URL") or DEFAULT_ANKICONNECT_URL
    )
    user_agent: str = field(default_factory=lambda: f"anime365-cli/{__version__}")
    use_keyring: bool = field(
        default_factory=lambda: (
            os.environ.get("ANIME365_NO_KEYRING", "").lower() not in {"1", "true", "yes"}
        )
    )
    _anime365_token_override: str | None = field(default=None, repr=False)
    _anilist_token_override: str | None = field(default=None, repr=False)
    _anilist_username_override: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        custom_data = self.data_dir is not None
        if self.data_dir is None:
            self.data_dir = default_data_dir()
        if self.cache_dir is None:
            self.cache_dir = self.data_dir if custom_data else default_cache_dir()
        if self.log_dir is None:
            self.log_dir = self.data_dir if custom_data else default_log_dir()

    @property
    def db_path(self) -> Path:
        assert self.data_dir is not None
        return self.data_dir / "state.db"

    @property
    def config_path(self) -> Path:
        assert self.data_dir is not None
        return self.data_dir / "config.json"

    @property
    def subs_dir(self) -> Path:
        assert self.cache_dir is not None
        return self.cache_dir / "subtitles"

    @property
    def clips_dir(self) -> Path:
        assert self.cache_dir is not None
        return self.cache_dir / "clips"

    @property
    def frames_dir(self) -> Path:
        assert self.cache_dir is not None
        return self.cache_dir / "frames"

    @property
    def daemon_log_path(self) -> Path:
        assert self.log_dir is not None
        return self.log_dir / "sync-daemon.log"

    def ensure_dirs(self) -> None:
        assert self.data_dir is not None and self.cache_dir is not None and self.log_dir is not None
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.subs_dir.mkdir(parents=True, exist_ok=True)
        self.clips_dir.mkdir(parents=True, exist_ok=True)
        self.frames_dir.mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)

    def load_config_json(self) -> dict[str, Any]:
        if not self.config_path.exists():
            return {}
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def save_config_json(self, updates: dict[str, Any]) -> dict[str, Any]:
        self.ensure_dirs()
        current = self.load_config_json()
        current.update(updates)
        tmp = self.config_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(current, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(self.config_path)
        return current

    def _keyring_get(self, key: str) -> str | None:
        if not self.use_keyring:
            return None
        try:
            value = keyring.get_password(KEYRING_SERVICE, key)
            return value.strip() if value and value.strip() else None
        except KeyringError:
            return None

    def _keyring_set(self, key: str, value: str) -> bool:
        if not self.use_keyring:
            return False
        try:
            keyring.set_password(KEYRING_SERVICE, key, value)
            return True
        except KeyringError:
            return False

    def _keyring_delete(self, key: str) -> bool:
        if not self.use_keyring:
            return False
        try:
            keyring.delete_password(KEYRING_SERVICE, key)
            return True
        except KeyringError:
            return False

    def get_anime365_token(self) -> str | None:
        if self._anime365_token_override is not None:
            return self._anime365_token_override or None
        env_val = os.environ.get("ANIME365_ACCESS_TOKEN", "").strip()
        if env_val:
            return env_val
        return self._keyring_get(KEYRING_ANIME365_TOKEN)

    def set_anime365_token(self, token: str) -> str:
        clean = token.strip()
        self._anime365_token_override = clean
        if self._keyring_set(KEYRING_ANIME365_TOKEN, clean):
            return "keyring"
        raise RuntimeError(
            "OS Keychain is unavailable. Set ANIME365_ACCESS_TOKEN in your environment instead."
        )

    def clear_anime365_token(self) -> bool:
        self._anime365_token_override = None
        return self._keyring_delete(KEYRING_ANIME365_TOKEN)

    def get_anilist_token(self) -> str | None:
        if self._anilist_token_override is not None:
            return self._anilist_token_override or None
        env_val = os.environ.get("ANILIST_ACCESS_TOKEN", "").strip()
        if env_val:
            return env_val
        return self._keyring_get(KEYRING_ANILIST_TOKEN)

    def set_anilist_token(self, token: str) -> str:
        clean = token.strip()
        self._anilist_token_override = clean
        if self._keyring_set(KEYRING_ANILIST_TOKEN, clean):
            return "keyring"
        raise RuntimeError(
            "OS Keychain is unavailable. Set ANILIST_ACCESS_TOKEN in your environment instead."
        )

    def clear_anilist_token(self) -> bool:
        self._anilist_token_override = None
        return self._keyring_delete(KEYRING_ANILIST_TOKEN)

    def get_anilist_username(self) -> str | None:
        if self._anilist_username_override is not None:
            return self._anilist_username_override or None
        env_val = os.environ.get("ANILIST_USERNAME", "").strip()
        if env_val:
            return env_val
        cfg_val = self.load_config_json().get("anilist_username")
        return str(cfg_val).strip() if cfg_val else None

    def set_anilist_username(self, username: str) -> None:
        clean = username.strip()
        self._anilist_username_override = clean
        self.save_config_json({"anilist_username": clean})
