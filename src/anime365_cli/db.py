# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""Async SQLite (WAL + FTS5) store for catalog IDs, 3-way sync, caches, and subtitles."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote as url_quote

import aiosqlite

_MAX_EPISODE_NUM = 100_000
_STUDIO_SCOPE_BASE_RE = re.compile(r"^(?:global|(?:al|a365):([1-9]\d*))$")
_STUDIO_SCOPE_EP_RE = re.compile(r"^(al|a365):([1-9]\d*):ep:(.+)$")


def parse_episode_spec(spec: str) -> list[tuple[int, int]]:
    """Parse episode spec like '7', '8-10', '7,11-12' into merged sorted (lo, hi) intervals."""
    raw = spec.strip()
    if not raw:
        raise ValueError("Episode spec cannot be empty.")
    intervals: list[tuple[int, int]] = []
    for token in raw.split(","):
        part = token.strip()
        if not part:
            raise ValueError(f"Invalid episode spec '{spec}': empty item.")
        if "-" in part:
            bounds = part.split("-")
            if len(bounds) != 2 or not bounds[0].isdigit() or not bounds[1].isdigit():
                raise ValueError(f"Invalid episode range '{part}' in '{spec}'.")
            lo, hi = int(bounds[0]), int(bounds[1])
            if lo < 1 or hi < lo or hi > _MAX_EPISODE_NUM:
                raise ValueError(
                    f"Invalid episode range '{part}': bounds must satisfy "
                    f"1 <= start <= end <= {_MAX_EPISODE_NUM}."
                )
            intervals.append((lo, hi))
        else:
            if not part.isdigit():
                raise ValueError(f"Invalid episode number '{part}' in '{spec}'.")
            num = int(part)
            if num < 1 or num > _MAX_EPISODE_NUM:
                raise ValueError(
                    f"Invalid episode number '{part}': must be in 1..{_MAX_EPISODE_NUM}."
                )
            intervals.append((num, num))
    intervals.sort()
    merged: list[tuple[int, int]] = []
    for lo, hi in intervals:
        if merged and lo <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return merged


def format_episode_intervals(intervals: list[tuple[int, int]]) -> str:
    """Format merged sorted (lo, hi) intervals into canonical string like '7,11-12'."""
    return ",".join(f"{lo}-{hi}" if lo != hi else str(lo) for lo, hi in intervals)


def episode_intervals_contain(intervals: list[tuple[int, int]], episode_number: int) -> bool:
    return any(lo <= episode_number <= hi for lo, hi in intervals)


def episode_intervals_span(intervals: list[tuple[int, int]]) -> int:
    return sum(hi - lo + 1 for lo, hi in intervals)


def episode_intervals_min_span(intervals: list[tuple[int, int]], episode_number: int) -> int:
    """Return width of the tightest interval containing `episode_number`."""
    return min(hi - lo + 1 for lo, hi in intervals if lo <= episode_number <= hi)


def parse_studio_scope(scope_key: str) -> tuple[str, int | None, list[tuple[int, int]] | None]:
    """Parse scope key into (kind, target_id, episode_intervals)."""
    raw = scope_key.strip()
    if raw == "global":
        return "global", None, None
    m_ep = _STUDIO_SCOPE_EP_RE.match(raw)
    if m_ep:
        kind, id_s, ep_spec = m_ep.group(1), m_ep.group(2), m_ep.group(3)
        return kind, int(id_s), parse_episode_spec(ep_spec)
    m_base = _STUDIO_SCOPE_BASE_RE.match(raw)
    if m_base:
        kind, id_s = raw.split(":", 1)
        return kind, int(id_s), None
    raise ValueError(
        f"Invalid scope '{scope_key}'. Expected 'global', 'al:<id>', 'a365:<id>', "
        "'al:<id>:ep:<spec>', or 'a365:<id>:ep:<spec>' (e.g. 'a365:8814:ep:8-10')."
    )


def normalize_studio_scope(scope: str, *, episodes: str | None = None) -> str:
    """Validate and canonicalize a studio preference scope (with optional --episodes spec)."""
    kind, target_id, intervals = parse_studio_scope(scope)
    if episodes is not None:
        if kind == "global":
            raise ValueError("Cannot combine --episodes with 'global' scope.")
        if intervals is not None:
            raise ValueError(
                f"Scope '{scope}' already includes ':ep:'; omit --episodes or pass base scope."
            )
        intervals = parse_episode_spec(episodes)
    if kind == "global":
        return "global"
    base = f"{kind}:{target_id}"
    if intervals is not None:
        return f"{base}:ep:{format_episode_intervals(intervals)}"
    return base


def select_studio_pref(
    prefs: list[dict[str, Any]],
    *,
    anilist_id: int | None = None,
    series_id: int | None = None,
    episode_number: int | None = None,
) -> dict[str, Any] | None:
    """Select the highest-precedence preference for (anilist_id, series_id, episode_number).

    Precedence:
      1. Episode-scoped `al:<id>:ep:<spec>` matching `episode_number` (narrowest span, newest).
      2. Episode-scoped `a365:<id>:ep:<spec>` matching `episode_number` (narrowest span, newest).
      3. Series-scoped `al:<id>`.
      4. Series-scoped `a365:<id>`.
      5. `global`.
    """
    if not prefs:
        return None

    by_key: dict[str, dict[str, Any]] = {}
    al_ep_hits: list[tuple[int, int, int, str, dict[str, Any]]] = []
    a365_ep_hits: list[tuple[int, int, int, str, dict[str, Any]]] = []

    for row in prefs:
        key = str(row.get("scope_key") or "")
        by_key[key] = row
        if episode_number is None or ":ep:" not in key:
            continue
        try:
            kind, tid, intervals = parse_studio_scope(key)
        except ValueError:
            continue
        if intervals is None or not episode_intervals_contain(intervals, episode_number):
            continue
        matched_span = episode_intervals_min_span(intervals, episode_number)
        total_span = episode_intervals_span(intervals)
        updated = int(row.get("updated_at") or 0)
        if kind == "al" and anilist_id is not None and tid == anilist_id:
            al_ep_hits.append((matched_span, total_span, -updated, key, row))
        elif kind == "a365" and series_id is not None and tid == series_id:
            a365_ep_hits.append((matched_span, total_span, -updated, key, row))

    if al_ep_hits:
        al_ep_hits.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
        return al_ep_hits[0][4]
    if a365_ep_hits:
        a365_ep_hits.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
        return a365_ep_hits[0][4]

    if anilist_id is not None and f"al:{anilist_id}" in by_key:
        return by_key[f"al:{anilist_id}"]
    if series_id is not None and f"a365:{series_id}" in by_key:
        return by_key[f"a365:{series_id}"]
    return by_key.get("global")


class SchemaVersionError(RuntimeError):
    """Raised when the SQLite database schema version is incompatible with this CLI."""


@dataclass(frozen=True, slots=True)
class Migration:
    """Forward-only SQLite schema migration tracked via PRAGMA user_version.

    Each migration executes atomically inside ``BEGIN IMMEDIATE ... COMMIT``
    together with ``PRAGMA user_version = <version>`` (no ``executescript()``).
    Set ``disable_foreign_keys=True`` for SQLite 12-step table rebuilds; the
    runner enforces ``PRAGMA foreign_key_check`` before committing and always
    restores ``PRAGMA foreign_keys=ON`` afterwards.
    """

    version: int
    name: str
    statements: tuple[str, ...] = ()
    fn: Callable[[aiosqlite.Connection], Awaitable[None]] | None = None
    disable_foreign_keys: bool = False


_V1_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS series_index (
        series_id INTEGER PRIMARY KEY,
        anilist_id INTEGER,
        mal_id INTEGER,
        anidb_id INTEGER,
        title_romaji TEXT,
        title_ru TEXT,
        title_en TEXT,
        series_type TEXT,
        episodes_count INTEGER,
        is_airing INTEGER,
        is_active INTEGER,
        year INTEGER,
        season TEXT,
        url TEXT,
        updated_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_series_anilist ON series_index(anilist_id)",
    "CREATE INDEX IF NOT EXISTS idx_series_mal ON series_index(mal_id)",
    "CREATE INDEX IF NOT EXISTS idx_series_anidb ON series_index(anidb_id)",
    """
    CREATE TABLE IF NOT EXISTS fribb_map (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        anilist_id INTEGER,
        mal_id INTEGER,
        anidb_id INTEGER,
        tvdb_id INTEGER,
        tmdb_id INTEGER,
        kitsu_id INTEGER,
        imdb_id TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_fribb_anilist ON fribb_map(anilist_id)",
    "CREATE INDEX IF NOT EXISTS idx_fribb_mal ON fribb_map(mal_id)",
    "CREATE INDEX IF NOT EXISTS idx_fribb_anidb ON fribb_map(anidb_id)",
    """
    CREATE TABLE IF NOT EXISTS id_overrides (
        anilist_id INTEGER PRIMARY KEY,
        series_id INTEGER NOT NULL,
        episode_offset INTEGER NOT NULL DEFAULT 0,
        max_episodes INTEGER,
        note TEXT,
        updated_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_baseline (
        anilist_id INTEGER NOT NULL,
        series_id INTEGER NOT NULL,
        base_al_status TEXT,
        base_al_progress INTEGER,
        base_al_score_raw INTEGER,
        base_al_updated_at INTEGER,
        base_a365_status TEXT,
        base_a365_episodes INTEGER,
        base_a365_score INTEGER,
        base_a365_updated_at TEXT,
        last_synced_at INTEGER NOT NULL,
        PRIMARY KEY (anilist_id, series_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_audit (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL,
        anilist_id INTEGER,
        series_id INTEGER,
        action TEXT NOT NULL,
        detail_json TEXT NOT NULL,
        created_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sync_audit_run ON sync_audit(run_id)",
    """
    CREATE TABLE IF NOT EXISTS studio_prefs (
        scope_key TEXT PRIMARY KEY,
        translation_type TEXT,
        author_pattern TEXT,
        quality_type TEXT,
        min_height INTEGER,
        updated_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS translation_cache (
        series_id INTEGER PRIMARY KEY,
        payload_json TEXT NOT NULL,
        is_airing INTEGER NOT NULL DEFAULT 0,
        checked_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS subtitle_docs (
        translation_id INTEGER PRIMARY KEY,
        series_id INTEGER NOT NULL,
        anilist_id INTEGER,
        episode_id INTEGER NOT NULL,
        episode_int INTEGER,
        lang TEXT NOT NULL,
        quality_type TEXT,
        authors TEXT,
        line_count INTEGER NOT NULL,
        char_count INTEGER NOT NULL,
        duration_ms INTEGER NOT NULL,
        raw_path TEXT,
        indexed_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sub_docs_series ON subtitle_docs(series_id)",
    "CREATE INDEX IF NOT EXISTS idx_sub_docs_anilist ON subtitle_docs(anilist_id)",
    "CREATE INDEX IF NOT EXISTS idx_sub_docs_lang ON subtitle_docs(lang)",
    """
    CREATE TABLE IF NOT EXISTS subtitle_lines (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        translation_id INTEGER NOT NULL
            REFERENCES subtitle_docs(translation_id) ON DELETE CASCADE,
        line_index INTEGER NOT NULL,
        start_ms INTEGER NOT NULL,
        end_ms INTEGER NOT NULL,
        style TEXT,
        text TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_sub_lines_trans_idx
        ON subtitle_lines(translation_id, line_index)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_sub_lines_trans_ms
        ON subtitle_lines(translation_id, start_ms)
    """,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS subtitle_fts USING fts5(
        text,
        content='subtitle_lines',
        content_rowid='id',
        tokenize='unicode61'
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS subtitle_lines_ai AFTER INSERT ON subtitle_lines BEGIN
        INSERT INTO subtitle_fts(rowid, text) VALUES (new.id, new.text);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS subtitle_lines_ad AFTER DELETE ON subtitle_lines BEGIN
        INSERT INTO subtitle_fts(subtitle_fts, rowid, text) VALUES ('delete', old.id, old.text);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS subtitle_lines_au AFTER UPDATE ON subtitle_lines BEGIN
        INSERT INTO subtitle_fts(subtitle_fts, rowid, text) VALUES ('delete', old.id, old.text);
        INSERT INTO subtitle_fts(rowid, text) VALUES (new.id, new.text);
    END
    """,
)

SCHEMA_SQL = ";\n\n".join(stmt.strip() for stmt in _V1_STATEMENTS) + ";\n"

MIGRATIONS: tuple[Migration, ...] = (
    Migration(version=1, name="initial_schema", statements=_V1_STATEMENTS),
)
SCHEMA_VERSION: int = MIGRATIONS[-1].version


def _validate_migrations(migrations: Sequence[Migration]) -> int:
    if not migrations:
        raise ValueError("MIGRATIONS must contain at least one migration.")
    for expected, migration in enumerate(migrations, start=1):
        if migration.version != expected:
            raise ValueError(
                f"Expected migration version {expected}, got {migration.version} "
                f"({migration.name})."
            )
    return migrations[-1].version


async def _read_user_version(conn: aiosqlite.Connection) -> int:
    async with conn.execute("PRAGMA user_version;") as cur:
        row = await cur.fetchone()
        return int(row[0]) if row else 0


async def _has_existing_tables(conn: aiosqlite.Connection) -> bool:
    async with conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' LIMIT 1"
    ) as cur:
        return (await cur.fetchone()) is not None


async def _backup_before_migration(
    conn: aiosqlite.Connection,
    db_path: Path,
    from_version: int,
) -> Path | None:
    raw = str(db_path)
    if raw == ":memory:" or raw.startswith("file:"):
        return None
    backup_path = db_path.with_name(f"{db_path.name}.bak-v{from_version}")
    if backup_path.exists():
        return backup_path
    tmp_path = db_path.with_name(f"{db_path.name}.bak-v{from_version}.{os.getpid()}.{id(conn)}.tmp")
    try:
        dst = await aiosqlite.connect(tmp_path)
        try:
            await conn.backup(dst)
        finally:
            await dst.close()
        if not backup_path.exists():
            os.replace(tmp_path, backup_path)
    finally:
        tmp_path.unlink(missing_ok=True)
    return backup_path


async def apply_migrations(
    conn: aiosqlite.Connection,
    db_path: Path,
    migrations: Sequence[Migration] = MIGRATIONS,
) -> int:
    """Bring SQLite schema up to ``migrations[-1].version`` atomically.

    - Fails fast with ``SchemaVersionError`` if the database is newer than the CLI.
    - Creates a WAL-safe snapshot via SQLite Online Backup API before applying
      post-baseline (v2+) upgrades to an existing database.
    - Uses ``BEGIN IMMEDIATE`` + double-checked ``PRAGMA user_version`` so
      concurrent CLI / daemon startups race safely.
    """
    target_version = _validate_migrations(migrations)
    current = await _read_user_version(conn)
    if current > target_version:
        raise SchemaVersionError(
            f"Database '{db_path}' has schema version {current}, "
            f"newer than supported version {target_version}. Upgrade anime365-cli."
        )
    if current == target_version:
        return current

    pending = [m for m in migrations if m.version > current]
    if await _has_existing_tables(conn) and any(m.version > 1 for m in pending):
        await _backup_before_migration(conn, db_path, current)

    for migration in pending:
        if migration.disable_foreign_keys:
            if conn.in_transaction:
                await conn.commit()
            await conn.execute("PRAGMA foreign_keys=OFF;")
        try:
            await conn.execute("BEGIN IMMEDIATE;")
            in_tx = True
            try:
                live = await _read_user_version(conn)
                if live > target_version:
                    raise SchemaVersionError(
                        f"Database '{db_path}' has schema version {live}, "
                        f"newer than supported version {target_version}. Upgrade anime365-cli."
                    )
                if live >= migration.version:
                    await conn.rollback()
                    in_tx = False
                    continue
                for stmt in migration.statements:
                    await conn.execute(stmt)
                if migration.fn is not None:
                    await migration.fn(conn)
                if migration.disable_foreign_keys:
                    async with conn.execute("PRAGMA foreign_key_check;") as cur:
                        violations = list(await cur.fetchall())
                    if violations:
                        raise RuntimeError(
                            f"Migration v{migration.version} ({migration.name}) "
                            f"failed foreign_key_check with {len(violations)} violation(s)."
                        )
                await conn.execute(f"PRAGMA user_version = {migration.version};")
                await conn.commit()
                in_tx = False
            except Exception:
                if in_tx:
                    await conn.rollback()
                raise
        finally:
            if migration.disable_foreign_keys:
                await conn.execute("PRAGMA foreign_keys=ON;")

    return await _read_user_version(conn)


def _now() -> int:
    return int(time.time())


def _coerce_int(value: Any) -> int | None:
    """Coerce scalar, list, or Fribb-style dict ({'tv': 123} / {'movie': [456]}) to int."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        s = value.strip()
        if s and (s.isdigit() or (s.startswith("-") and s[1:].isdigit())):
            return int(s)
        return None
    if isinstance(value, list):
        for item in value:
            coerced = _coerce_int(item)
            if coerced is not None:
                return coerced
        return None
    if isinstance(value, dict):
        for key in ("tv", "movie"):
            if key in value:
                coerced = _coerce_int(value[key])
                if coerced is not None:
                    return coerced
        for item in value.values():
            coerced = _coerce_int(item)
            if coerced is not None:
                return coerced
        return None
    return None


def _coerce_imdb_id(value: Any) -> str | None:
    """Coerce Fribb imdb_id (str or list[str]) into a single string."""
    if value is None:
        return None
    if isinstance(value, str):
        s = value.strip()
        return s or None
    if isinstance(value, list):
        for item in value:
            coerced = _coerce_imdb_id(item)
            if coerced is not None:
                return coerced
        return None
    if isinstance(value, dict):
        for item in value.values():
            coerced = _coerce_imdb_id(item)
            if coerced is not None:
                return coerced
        return None
    return str(value)


_FTS_TOKEN_RE = re.compile(r"\S+")


def _escape_fts5_literal(query: str) -> str:
    """Escape arbitrary user text as literal double-quoted FTS5 terms."""
    tokens = _FTS_TOKEN_RE.findall(query.strip())
    if not tokens:
        return ""
    return " ".join('"' + tok.replace('"', '""') + '"' for tok in tokens)


class Store:
    """Async SQLite store shared across CLI commands and sync worker."""

    def __init__(self, db_path: Path, *, migrations: Sequence[Migration] = MIGRATIONS) -> None:
        self.db_path = db_path
        self._migrations: tuple[Migration, ...] = tuple(migrations)
        self._conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()

    async def open(self) -> None:
        if self._conn is not None:
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self.db_path)
        try:
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA busy_timeout=5000;")
            await conn.execute("PRAGMA journal_mode=WAL;")
            await conn.execute("PRAGMA synchronous=NORMAL;")
            await conn.execute("PRAGMA foreign_keys=ON;")
            await apply_migrations(conn, self.db_path, self._migrations)
        except Exception:
            await conn.close()
            raise
        self._conn = conn

    async def get_schema_version(self) -> int:
        return await _read_user_version(self.conn)

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Store is not open; call await store.open() first.")
        return self._conn

    # ----- Meta -----

    async def get_meta(self, key: str) -> str | None:
        async with self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)) as cur:
            row = await cur.fetchone()
            return str(row["value"]) if row else None

    async def set_meta(self, key: str, value: str) -> None:
        await self.conn.execute(
            """
            INSERT INTO meta(key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """,
            (key, value, _now()),
        )
        await self.conn.commit()

    async def get_meta_json(self, key: str) -> dict[str, Any] | None:
        raw = await self.get_meta(key)
        if not raw:
            return None
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except ValueError:
            return None

    async def set_meta_json(self, key: str, value: dict[str, Any]) -> None:
        await self.set_meta(key, json.dumps(value, ensure_ascii=False, separators=(",", ":")))

    @property
    def is_open(self) -> bool:
        return self._conn is not None

    # ----- Series Index -----

    async def upsert_series_batch(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        now = _now()
        params = [
            (
                r["series_id"],
                r.get("anilist_id"),
                r.get("mal_id"),
                r.get("anidb_id"),
                r.get("title_romaji"),
                r.get("title_ru"),
                r.get("title_en"),
                r.get("series_type"),
                r.get("episodes_count"),
                r.get("is_airing"),
                r.get("is_active"),
                r.get("year"),
                r.get("season"),
                r.get("url"),
                now,
            )
            for r in rows
        ]
        await self.conn.executemany(
            """
            INSERT INTO series_index(
                series_id, anilist_id, mal_id, anidb_id,
                title_romaji, title_ru, title_en, series_type,
                episodes_count, is_airing, is_active, year, season, url, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(series_id) DO UPDATE SET
                anilist_id=excluded.anilist_id,
                mal_id=excluded.mal_id,
                anidb_id=excluded.anidb_id,
                title_romaji=excluded.title_romaji,
                title_ru=excluded.title_ru,
                title_en=excluded.title_en,
                series_type=excluded.series_type,
                episodes_count=excluded.episodes_count,
                is_airing=excluded.is_airing,
                is_active=excluded.is_active,
                year=excluded.year,
                season=excluded.season,
                url=excluded.url,
                updated_at=excluded.updated_at
            """,
            params,
        )
        await self.conn.commit()
        return len(params)

    async def lookup_series_by_id(self, series_id: int) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM series_index WHERE series_id = ?", (series_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def lookup_series_by_anilist(self, anilist_id: int) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM series_index WHERE anilist_id = ? "
            "ORDER BY is_active DESC, series_id ASC",
            (anilist_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def lookup_series_by_mal(self, mal_id: int) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM series_index WHERE mal_id = ? ORDER BY is_active DESC, series_id ASC",
            (mal_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def lookup_series_by_anidb(self, anidb_id: int) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM series_index WHERE anidb_id = ? ORDER BY is_active DESC, series_id ASC",
            (anidb_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def lookup_series_bulk_by_anilist(
        self, anilist_ids: list[int]
    ) -> dict[int, dict[str, Any]]:
        if not anilist_ids:
            return {}
        result: dict[int, dict[str, Any]] = {}
        for i in range(0, len(anilist_ids), 500):
            chunk = anilist_ids[i : i + 500]
            placeholders = ",".join("?" for _ in chunk)
            sql = (
                f"SELECT * FROM series_index WHERE anilist_id IN ({placeholders}) "
                "ORDER BY is_active DESC, series_id ASC"
            )
            async with self.conn.execute(sql, chunk) as cur:
                for row in await cur.fetchall():
                    d = dict(row)
                    aid = d["anilist_id"]
                    if aid is not None and aid not in result:
                        result[aid] = d
        return result

    async def lookup_series_bulk_by_id(self, series_ids: list[int]) -> dict[int, dict[str, Any]]:
        if not series_ids:
            return {}
        result: dict[int, dict[str, Any]] = {}
        unique = sorted(set(series_ids))
        for i in range(0, len(unique), 500):
            chunk = unique[i : i + 500]
            placeholders = ",".join("?" for _ in chunk)
            sql = f"SELECT * FROM series_index WHERE series_id IN ({placeholders})"
            async with self.conn.execute(sql, chunk) as cur:
                for row in await cur.fetchall():
                    d = dict(row)
                    result[int(d["series_id"])] = d
        return result

    async def update_series_anilist_ids(self, pairs: list[tuple[int, int]]) -> int:
        """Backfill missing anilist_id on cached series_index rows."""
        if not pairs:
            return 0
        now = _now()
        await self.conn.executemany(
            """
            UPDATE series_index
            SET anilist_id = ?, updated_at = ?
            WHERE series_id = ? AND anilist_id IS NULL
            """,
            [(anilist_id, now, series_id) for series_id, anilist_id in pairs],
        )
        await self.conn.commit()
        return len(pairs)

    async def lookup_series_bulk_by_mal(self, mal_ids: list[int]) -> dict[int, dict[str, Any]]:
        if not mal_ids:
            return {}
        result: dict[int, dict[str, Any]] = {}
        for i in range(0, len(mal_ids), 500):
            chunk = mal_ids[i : i + 500]
            placeholders = ",".join("?" for _ in chunk)
            sql = (
                f"SELECT * FROM series_index WHERE mal_id IN ({placeholders}) "
                "ORDER BY is_active DESC, series_id ASC"
            )
            async with self.conn.execute(sql, chunk) as cur:
                for row in await cur.fetchall():
                    d = dict(row)
                    mid = d["mal_id"]
                    if mid is not None and mid not in result:
                        result[mid] = d
        return result

    async def get_max_series_id(self) -> int:
        async with self.conn.execute("SELECT COALESCE(MAX(series_id), 0) FROM series_index") as cur:
            row = await cur.fetchone()
            return int(row[0]) if row else 0

    async def search_series_index(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        like = f"%{query.strip()}%"
        async with self.conn.execute(
            """
            SELECT * FROM series_index
            WHERE title_romaji LIKE ? OR title_ru LIKE ? OR title_en LIKE ?
            ORDER BY is_active DESC, year DESC, series_id DESC
            LIMIT ?
            """,
            (like, like, like, limit),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    # ----- Fribb cross-DB map -----

    async def replace_fribb_map(self, rows: list[dict[str, Any]]) -> int:
        params: list[tuple[Any, ...]] = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            al_id = _coerce_int(r.get("anilist_id"))
            mal_id = _coerce_int(r.get("mal_id"))
            anidb_id = _coerce_int(r.get("anidb_id"))
            if not (al_id or mal_id or anidb_id):
                continue
            tvdb_id = _coerce_int(r.get("thetvdb_id"))
            if tvdb_id is None:
                tvdb_id = _coerce_int(r.get("tvdb_id"))
            tmdb_id = _coerce_int(r.get("themoviedb_id"))
            if tmdb_id is None:
                tmdb_id = _coerce_int(r.get("tmdb_id"))
            kitsu_id = _coerce_int(r.get("kitsu_id"))
            imdb_id = _coerce_imdb_id(r.get("imdb_id"))
            params.append((al_id, mal_id, anidb_id, tvdb_id, tmdb_id, kitsu_id, imdb_id))

        try:
            await self.conn.execute("DELETE FROM fribb_map")
            await self.conn.executemany(
                """
                INSERT INTO fribb_map(
                    anilist_id, mal_id, anidb_id, tvdb_id, tmdb_id, kitsu_id, imdb_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                params,
            )
            await self.conn.commit()
        except Exception:
            await self.conn.rollback()
            raise
        await self.set_meta("fribb_synced_at", str(_now()))
        return len(params)

    async def lookup_fribb_by_anilist(self, anilist_id: int) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM fribb_map WHERE anilist_id = ? LIMIT 1", (anilist_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def lookup_fribb_by_mal(self, mal_id: int) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM fribb_map WHERE mal_id = ? LIMIT 1", (mal_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def lookup_fribb_bulk_by_mal(self, mal_ids: list[int]) -> dict[int, dict[str, Any]]:
        if not mal_ids:
            return {}
        result: dict[int, dict[str, Any]] = {}
        unique = sorted(set(mal_ids))
        for i in range(0, len(unique), 500):
            chunk = unique[i : i + 500]
            placeholders = ",".join("?" for _ in chunk)
            sql = f"SELECT * FROM fribb_map WHERE mal_id IN ({placeholders})"
            async with self.conn.execute(sql, chunk) as cur:
                for row in await cur.fetchall():
                    d = dict(row)
                    mid = d.get("mal_id")
                    if mid is not None and int(mid) not in result:
                        result[int(mid)] = d
        return result

    # ----- ID Overrides -----

    async def get_override_by_anilist(self, anilist_id: int) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM id_overrides WHERE anilist_id = ?", (anilist_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_overrides_by_series(self, series_id: int) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM id_overrides WHERE series_id = ? ORDER BY episode_offset ASC",
            (series_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def set_override(
        self,
        anilist_id: int,
        series_id: int,
        *,
        episode_offset: int = 0,
        max_episodes: int | None = None,
        note: str | None = None,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO id_overrides(
                anilist_id, series_id, episode_offset, max_episodes, note, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(anilist_id) DO UPDATE SET
                series_id=excluded.series_id,
                episode_offset=excluded.episode_offset,
                max_episodes=excluded.max_episodes,
                note=excluded.note,
                updated_at=excluded.updated_at
            """,
            (anilist_id, series_id, episode_offset, max_episodes, note, _now()),
        )
        await self.conn.commit()

    async def list_overrides(self) -> list[dict[str, Any]]:
        async with self.conn.execute("SELECT * FROM id_overrides ORDER BY anilist_id ASC") as cur:
            return [dict(r) for r in await cur.fetchall()]

    # ----- 3-Way Sync Baseline & Audit -----

    async def get_all_sync_baselines(self) -> dict[tuple[int, int], dict[str, Any]]:
        async with self.conn.execute("SELECT * FROM sync_baseline") as cur:
            rows = [dict(r) for r in await cur.fetchall()]
        return {(int(r["anilist_id"]), int(r["series_id"])): r for r in rows}

    async def upsert_sync_baseline(
        self,
        *,
        anilist_id: int,
        series_id: int,
        base_al_status: str | None,
        base_al_progress: int | None,
        base_al_score_raw: int | None,
        base_al_updated_at: int | None,
        base_a365_status: str | None,
        base_a365_episodes: int | None,
        base_a365_score: int | None,
        base_a365_updated_at: str | None,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO sync_baseline(
                anilist_id, series_id,
                base_al_status, base_al_progress, base_al_score_raw, base_al_updated_at,
                base_a365_status, base_a365_episodes, base_a365_score, base_a365_updated_at,
                last_synced_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(anilist_id, series_id) DO UPDATE SET
                base_al_status=excluded.base_al_status,
                base_al_progress=excluded.base_al_progress,
                base_al_score_raw=excluded.base_al_score_raw,
                base_al_updated_at=excluded.base_al_updated_at,
                base_a365_status=excluded.base_a365_status,
                base_a365_episodes=excluded.base_a365_episodes,
                base_a365_score=excluded.base_a365_score,
                base_a365_updated_at=excluded.base_a365_updated_at,
                last_synced_at=excluded.last_synced_at
            """,
            (
                anilist_id,
                series_id,
                base_al_status,
                base_al_progress,
                base_al_score_raw,
                base_al_updated_at,
                base_a365_status,
                base_a365_episodes,
                base_a365_score,
                base_a365_updated_at,
                _now(),
            ),
        )
        await self.conn.commit()

    async def delete_sync_baseline(self, anilist_id: int, series_id: int) -> None:
        await self.conn.execute(
            "DELETE FROM sync_baseline WHERE anilist_id = ? AND series_id = ?",
            (anilist_id, series_id),
        )
        await self.conn.commit()

    async def record_sync_audit(
        self,
        run_id: str,
        action: str,
        detail: dict[str, Any],
        *,
        anilist_id: int | None = None,
        series_id: int | None = None,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO sync_audit(run_id, anilist_id, series_id, action, detail_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (run_id, anilist_id, series_id, action, json.dumps(detail, ensure_ascii=False), _now()),
        )
        await self.conn.commit()

    async def get_recent_sync_audit(self, limit: int = 30) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM sync_audit ORDER BY id DESC LIMIT ?", (limit,)
        ) as cur:
            rows = []
            for r in await cur.fetchall():
                d = dict(r)
                d["detail"] = json.loads(d.pop("detail_json"))
                rows.append(d)
            return rows

    # ----- Studio Preferences -----

    async def get_studio_pref(self, scope_key: str) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM studio_prefs WHERE scope_key = ?", (scope_key,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def resolve_studio_pref(
        self,
        *,
        anilist_id: int | None = None,
        series_id: int | None = None,
        episode_number: int | None = None,
    ) -> dict[str, Any] | None:
        clauses: list[str] = ["scope_key = 'global'"]
        params: list[Any] = []
        if anilist_id is not None:
            clauses.append("scope_key = ?")
            params.append(f"al:{anilist_id}")
            if episode_number is not None:
                clauses.append("scope_key LIKE ?")
                params.append(f"al:{anilist_id}:ep:%")
        if series_id is not None:
            clauses.append("scope_key = ?")
            params.append(f"a365:{series_id}")
            if episode_number is not None:
                clauses.append("scope_key LIKE ?")
                params.append(f"a365:{series_id}:ep:%")
        sql = f"SELECT * FROM studio_prefs WHERE {' OR '.join(clauses)}"
        async with self.conn.execute(sql, params) as cur:
            rows = [dict(r) for r in await cur.fetchall()]
        return select_studio_pref(
            rows,
            anilist_id=anilist_id,
            series_id=series_id,
            episode_number=episode_number,
        )

    async def list_episode_studio_prefs(
        self, *, anilist_id: int | None = None, series_id: int | None = None
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if anilist_id is not None:
            clauses.append("scope_key LIKE ?")
            params.append(f"al:{anilist_id}:ep:%")
        if series_id is not None:
            clauses.append("scope_key LIKE ?")
            params.append(f"a365:{series_id}:ep:%")
        if not clauses:
            return []
        sql = f"SELECT * FROM studio_prefs WHERE {' OR '.join(clauses)} ORDER BY scope_key ASC"
        async with self.conn.execute(sql, params) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def set_studio_pref(
        self,
        scope_key: str,
        *,
        translation_type: str | None = None,
        author_pattern: str | None = None,
        quality_type: str | None = None,
        min_height: int | None = None,
    ) -> dict[str, Any]:
        now = _now()
        await self.conn.execute(
            """
            INSERT INTO studio_prefs(
                scope_key, translation_type, author_pattern, quality_type, min_height, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(scope_key) DO UPDATE SET
                translation_type=excluded.translation_type,
                author_pattern=excluded.author_pattern,
                quality_type=excluded.quality_type,
                min_height=excluded.min_height,
                updated_at=excluded.updated_at
            """,
            (scope_key, translation_type, author_pattern, quality_type, min_height, now),
        )
        await self.conn.commit()
        return {
            "scope_key": scope_key,
            "translation_type": translation_type,
            "author_pattern": author_pattern,
            "quality_type": quality_type,
            "min_height": min_height,
            "updated_at": now,
        }

    async def delete_studio_pref(self, scope_key: str) -> bool:
        cur = await self.conn.execute("DELETE FROM studio_prefs WHERE scope_key = ?", (scope_key,))
        await self.conn.commit()
        return cur.rowcount > 0

    async def list_studio_prefs(self, *, scope: str | None = None) -> list[dict[str, Any]]:
        if scope is None:
            async with self.conn.execute(
                "SELECT * FROM studio_prefs ORDER BY scope_key ASC"
            ) as cur:
                return [dict(r) for r in await cur.fetchall()]
        canonical = normalize_studio_scope(scope)
        kind, _, intervals = parse_studio_scope(canonical)
        if kind != "global" and intervals is None:
            async with self.conn.execute(
                "SELECT * FROM studio_prefs "
                "WHERE scope_key = ? OR scope_key LIKE ? "
                "ORDER BY scope_key ASC",
                (canonical, f"{canonical}:ep:%"),
            ) as cur:
                return [dict(r) for r in await cur.fetchall()]
        async with self.conn.execute(
            "SELECT * FROM studio_prefs WHERE scope_key = ? ORDER BY scope_key ASC",
            (canonical,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    # ----- Translation Cache -----

    async def get_translation_cache(
        self, series_id: int, *, max_age_seconds: int
    ) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT payload_json, checked_at FROM translation_cache WHERE series_id = ?",
            (series_id,),
        ) as cur:
            row = await cur.fetchone()
            if not row:
                return None
            if _now() - int(row["checked_at"]) > max_age_seconds:
                return None
            return json.loads(row["payload_json"])

    async def set_translation_cache(
        self, series_id: int, payload: dict[str, Any], *, is_airing: bool = False
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO translation_cache(series_id, payload_json, is_airing, checked_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(series_id) DO UPDATE SET
                payload_json=excluded.payload_json,
                is_airing=excluded.is_airing,
                checked_at=excluded.checked_at
            """,
            (series_id, json.dumps(payload, ensure_ascii=False), 1 if is_airing else 0, _now()),
        )
        await self.conn.commit()

    # ----- Subtitles + FTS5 -----

    async def upsert_subtitle_doc(
        self,
        *,
        translation_id: int,
        series_id: int,
        anilist_id: int | None,
        episode_id: int,
        episode_int: int | None,
        lang: str,
        quality_type: str | None,
        authors: str | None,
        duration_ms: int,
        raw_path: str | None,
        lines: list[dict[str, Any]],
    ) -> dict[str, Any]:
        char_count = sum(len(line["text"]) for line in lines)
        now = _now()
        async with self._write_lock:
            try:
                await self.conn.execute(
                    "DELETE FROM subtitle_lines WHERE translation_id = ?", (translation_id,)
                )
                await self.conn.execute(
                    """
                    INSERT INTO subtitle_docs(
                        translation_id, series_id, anilist_id, episode_id, episode_int,
                        lang, quality_type, authors, line_count, char_count, duration_ms,
                        raw_path, indexed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(translation_id) DO UPDATE SET
                        series_id=excluded.series_id,
                        anilist_id=excluded.anilist_id,
                        episode_id=excluded.episode_id,
                        episode_int=excluded.episode_int,
                        lang=excluded.lang,
                        quality_type=excluded.quality_type,
                        authors=excluded.authors,
                        line_count=excluded.line_count,
                        char_count=excluded.char_count,
                        duration_ms=excluded.duration_ms,
                        raw_path=excluded.raw_path,
                        indexed_at=excluded.indexed_at
                    """,
                    (
                        translation_id,
                        series_id,
                        anilist_id,
                        episode_id,
                        episode_int,
                        lang,
                        quality_type,
                        authors,
                        len(lines),
                        char_count,
                        duration_ms,
                        raw_path,
                        now,
                    ),
                )
                await self.conn.executemany(
                    """
                    INSERT INTO subtitle_lines(
                        translation_id, line_index, start_ms, end_ms, style, text
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            translation_id,
                            idx,
                            int(line["start_ms"]),
                            int(line["end_ms"]),
                            line.get("style"),
                            line["text"],
                        )
                        for idx, line in enumerate(lines)
                    ],
                )
                await self.conn.commit()
            except Exception:
                await self.conn.rollback()
                raise
        return {
            "translation_id": translation_id,
            "series_id": series_id,
            "anilist_id": anilist_id,
            "episode_id": episode_id,
            "episode_int": episode_int,
            "lang": lang,
            "quality_type": quality_type,
            "authors": authors,
            "line_count": len(lines),
            "char_count": char_count,
            "duration_ms": duration_ms,
            "raw_path": raw_path,
            "indexed_at": now,
        }

    async def get_subtitle_doc(self, translation_id: int) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM subtitle_docs WHERE translation_id = ?", (translation_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_subtitle_lines(
        self,
        translation_id: int,
        *,
        offset: int = 0,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        async with self.conn.execute(
            """
            SELECT line_index, start_ms, end_ms, style, text
            FROM subtitle_lines
            WHERE translation_id = ?
            ORDER BY line_index ASC
            LIMIT ? OFFSET ?
            """,
            (translation_id, limit, offset),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def get_all_subtitle_lines(self, translation_id: int) -> list[dict[str, Any]]:
        async with self.conn.execute(
            """
            SELECT line_index, start_ms, end_ms, style, text
            FROM subtitle_lines
            WHERE translation_id = ?
            ORDER BY line_index ASC
            """,
            (translation_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def search_subtitle_fts(
        self,
        query: str,
        *,
        lang: str | None = None,
        series_ids: list[int] | None = None,
        anilist_ids: list[int] | None = None,
        limit: int = 25,
        offset: int = 0,
    ) -> dict[str, Any]:
        clean_query = query.strip()
        if not clean_query:
            return {
                "total": 0,
                "offset": offset,
                "limit": limit,
                "has_more": False,
                "matches": [],
            }

        extra_clauses: list[str] = []
        extra_params: list[Any] = []
        if lang:
            extra_clauses.append("d.lang = ?")
            extra_params.append(lang)
        if series_ids:
            ph = ",".join("?" for _ in series_ids)
            extra_clauses.append(f"d.series_id IN ({ph})")
            extra_params.extend(series_ids)
        if anilist_ids:
            ph = ",".join("?" for _ in anilist_ids)
            extra_clauses.append(f"d.anilist_id IN ({ph})")
            extra_params.extend(anilist_ids)

        where_sql = " AND ".join(["subtitle_fts MATCH ?", *extra_clauses])
        count_sql = f"""
            SELECT COUNT(*)
            FROM subtitle_fts f
            JOIN subtitle_lines l ON l.id = f.rowid
            JOIN subtitle_docs d ON d.translation_id = l.translation_id
            WHERE {where_sql}
        """
        data_sql = f"""
            SELECT
                l.translation_id, l.line_index, l.start_ms, l.end_ms, l.text,
                d.series_id, d.anilist_id, d.episode_id, d.episode_int,
                d.lang, d.quality_type, d.authors,
                s.title_romaji, s.title_ru, s.title_en,
                bm25(subtitle_fts) AS rank_score
            FROM subtitle_fts f
            JOIN subtitle_lines l ON l.id = f.rowid
            JOIN subtitle_docs d ON d.translation_id = l.translation_id
            LEFT JOIN series_index s ON s.series_id = d.series_id
            WHERE {where_sql}
            ORDER BY rank_score ASC
            LIMIT ? OFFSET ?
        """

        async def _run_fts(fts_query: str) -> tuple[int, list[dict[str, Any]]]:
            params = [fts_query, *extra_params]
            async with self.conn.execute(count_sql, params) as cur:
                row = await cur.fetchone()
                cnt = int(row[0]) if row else 0
            async with self.conn.execute(data_sql, [*params, limit, offset]) as cur:
                rows = [dict(r) for r in await cur.fetchall()]
            return cnt, rows

        try:
            total, matches = await _run_fts(clean_query)
        except aiosqlite.OperationalError:
            escaped = _escape_fts5_literal(clean_query)
            if not escaped:
                return {
                    "total": 0,
                    "offset": offset,
                    "limit": limit,
                    "has_more": False,
                    "matches": [],
                }
            total, matches = await _run_fts(escaped)

        return {
            "total": total,
            "offset": offset,
            "limit": limit,
            "has_more": offset + len(matches) < total,
            "matches": matches,
        }

    async def get_stats(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        for table in (
            "series_index",
            "fribb_map",
            "id_overrides",
            "sync_baseline",
            "studio_prefs",
            "translation_cache",
            "subtitle_docs",
            "subtitle_lines",
        ):
            async with self.conn.execute(f"SELECT COUNT(*) FROM {table}") as cur:
                row = await cur.fetchone()
                counts[table] = int(row[0]) if row else 0
        meta: dict[str, str] = {}
        async with self.conn.execute("SELECT key, value FROM meta") as cur:
            for r in await cur.fetchall():
                meta[str(r["key"])] = str(r["value"])
        schema_version = await self.get_schema_version()
        return {
            "counts": counts,
            "meta": meta,
            "db_path": str(self.db_path),
            "schema_version": schema_version,
        }


def search_quotes_sync(
    db_path: Path,
    query: str,
    *,
    lang: str | None = None,
    series_ids: list[int] | None = None,
    anilist_ids: list[int] | None = None,
    limit: int = 25,
    offset: int = 0,
) -> dict[str, Any]:
    """Fast stdlib-only offline FTS5 search without initializing async/HTTP layers."""
    clean_query = query.strip()
    if not clean_query or not db_path.is_file():
        return {"total": 0, "offset": offset, "limit": limit, "has_more": False, "matches": []}

    extra_clauses: list[str] = []
    extra_params: list[Any] = []
    if lang:
        extra_clauses.append("d.lang = ?")
        extra_params.append(lang)
    if series_ids:
        ph = ",".join("?" for _ in series_ids)
        extra_clauses.append(f"d.series_id IN ({ph})")
        extra_params.extend(series_ids)
    if anilist_ids:
        ph = ",".join("?" for _ in anilist_ids)
        extra_clauses.append(f"d.anilist_id IN ({ph})")
        extra_params.extend(anilist_ids)

    where_sql = " AND ".join(["subtitle_fts MATCH ?", *extra_clauses])
    count_sql = f"""
        SELECT COUNT(*)
        FROM subtitle_fts f
        JOIN subtitle_lines l ON l.id = f.rowid
        JOIN subtitle_docs d ON d.translation_id = l.translation_id
        WHERE {where_sql}
    """
    data_sql = f"""
        SELECT
            l.translation_id, l.line_index, l.start_ms, l.end_ms, l.text,
            d.series_id, d.anilist_id, d.episode_id, d.episode_int,
            d.lang, d.quality_type, d.authors,
            s.title_romaji, s.title_ru, s.title_en,
            bm25(subtitle_fts) AS rank_score
        FROM subtitle_fts f
        JOIN subtitle_lines l ON l.id = f.rowid
        JOIN subtitle_docs d ON d.translation_id = l.translation_id
        LEFT JOIN series_index s ON s.series_id = d.series_id
        WHERE {where_sql}
        ORDER BY rank_score ASC
        LIMIT ? OFFSET ?
    """

    db_uri = f"file:{url_quote(str(db_path.resolve()), safe='/\\:')}?mode=ro"
    conn = sqlite3.connect(db_uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        ver_row = conn.execute("PRAGMA user_version;").fetchone()
        db_version = int(ver_row[0]) if ver_row else 0
        if db_version > SCHEMA_VERSION:
            raise SchemaVersionError(
                f"Database '{db_path}' has schema version {db_version}, "
                f"newer than supported version {SCHEMA_VERSION}. Upgrade anime365-cli."
            )

        def _run(fts_q: str) -> tuple[int, list[dict[str, Any]]]:
            params = [fts_q, *extra_params]
            row = conn.execute(count_sql, params).fetchone()
            cnt = int(row[0]) if row else 0
            rows = [dict(r) for r in conn.execute(data_sql, [*params, limit, offset]).fetchall()]
            return cnt, rows

        try:
            total, matches = _run(clean_query)
        except sqlite3.OperationalError:
            escaped = _escape_fts5_literal(clean_query)
            if not escaped:
                return {
                    "total": 0,
                    "offset": offset,
                    "limit": limit,
                    "has_more": False,
                    "matches": [],
                }
            try:
                total, matches = _run(escaped)
            except sqlite3.OperationalError:
                return {
                    "total": 0,
                    "offset": offset,
                    "limit": limit,
                    "has_more": False,
                    "matches": [],
                }
    finally:
        conn.close()

    return {
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(matches) < total,
        "matches": matches,
    }
