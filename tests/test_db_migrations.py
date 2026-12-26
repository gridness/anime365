# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""Tests for native SQLite PRAGMA user_version migrations and upgrade safety."""

from __future__ import annotations

import asyncio
import shutil
import sqlite3
from pathlib import Path

import aiosqlite
import pytest

from anime365_cli.db import (
    MIGRATIONS,
    SCHEMA_SQL,
    SCHEMA_VERSION,
    Migration,
    SchemaVersionError,
    Store,
    search_quotes_sync,
)


@pytest.mark.asyncio
async def test_fresh_db_stamps_schema_version_without_backup(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    store = Store(db_path)
    await store.open()
    try:
        assert await store.get_schema_version() == SCHEMA_VERSION
        stats = await store.get_stats()
        assert stats["schema_version"] == SCHEMA_VERSION

        async with store.conn.execute("PRAGMA integrity_check;") as cur:
            row = await cur.fetchone()
            assert row is not None and row[0] == "ok"
        async with store.conn.execute("PRAGMA foreign_key_check;") as cur:
            assert await cur.fetchall() == []
    finally:
        await store.close()

    assert list(tmp_path.glob("*.bak-*")) == []


@pytest.mark.asyncio
async def test_legacy_unversioned_db_upgrades_to_v1_preserving_data(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    # Simulate a pre-migration v0.2.2 database (user_version == 0 with live rows).
    raw = sqlite3.connect(db_path)
    try:
        raw.executescript(SCHEMA_SQL)
        raw.execute(
            "INSERT INTO studio_prefs(scope_key, translation_type, author_pattern, updated_at) "
            "VALUES ('global', 'subRu', 'YakuSub', 100)"
        )
        raw.execute(
            "INSERT INTO id_overrides(anilist_id, series_id, episode_offset, note, updated_at) "
            "VALUES (154587, 30414, 0, 'manual', 100)"
        )
        raw.execute(
            "INSERT INTO subtitle_docs(translation_id, series_id, anilist_id, episode_id, "
            "episode_int, lang, quality_type, authors, line_count, char_count, duration_ms, "
            "raw_path, indexed_at) VALUES (42, 30414, 154587, 1, 1, 'subEn', 'bd', 'CR', "
            "1, 12, 5000, NULL, 100)"
        )
        raw.execute(
            "INSERT INTO subtitle_lines(translation_id, line_index, start_ms, end_ms, style, text) "
            "VALUES (42, 0, 1000, 3000, 'Default', 'legacy quote')"
        )
        raw.commit()
        assert raw.execute("PRAGMA user_version;").fetchone()[0] == 0
    finally:
        raw.close()

    store = Store(db_path)
    await store.open()
    try:
        assert await store.get_schema_version() == SCHEMA_VERSION
        pref = await store.get_studio_pref("global")
        assert pref is not None and pref["author_pattern"] == "YakuSub"
        ovr = await store.get_override_by_anilist(154587)
        assert ovr is not None and ovr["series_id"] == 30414
        hits = await store.search_subtitle_fts("legacy")
        assert hits["total"] == 1
    finally:
        await store.close()

    # Stamping v0 -> v1 is non-destructive (CREATE IF NOT EXISTS) and skips creating .bak files.
    assert list(tmp_path.glob("*.bak-*")) == []


@pytest.mark.asyncio
async def test_forward_migration_creates_wal_safe_backup_and_is_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    v1_store = Store(db_path)
    await v1_store.open()
    try:
        await v1_store.set_studio_pref("global", translation_type="subRu", author_pattern="CR")
        await v1_store.set_meta("keep_me", "yes")
    finally:
        await v1_store.close()

    async def _backfill_note(conn: aiosqlite.Connection) -> None:
        await conn.execute("UPDATE studio_prefs SET note = 'migrated' WHERE note IS NULL")

    extended = (
        *MIGRATIONS,
        Migration(
            version=2,
            name="add_studio_pref_note",
            statements=("ALTER TABLE studio_prefs ADD COLUMN note TEXT",),
        ),
        Migration(
            version=3,
            name="backfill_studio_pref_note",
            fn=_backfill_note,
        ),
    )

    store = Store(db_path, migrations=extended)
    await store.open()
    try:
        assert await store.get_schema_version() == 3
        pref = await store.get_studio_pref("global")
        assert pref is not None and pref["note"] == "migrated"
        assert await store.get_meta("keep_me") == "yes"
    finally:
        await store.close()

    # Backup must be a self-contained WAL-safe snapshot at v1.
    backup = tmp_path / "state.db.bak-v1"
    assert backup.is_file()
    isolated = tmp_path / "isolated" / "restored.db"
    isolated.parent.mkdir()
    shutil.copy2(backup, isolated)
    bak_conn = sqlite3.connect(isolated)
    try:
        assert bak_conn.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
        assert bak_conn.execute("PRAGMA user_version;").fetchone()[0] == 1
        cols = [r[1] for r in bak_conn.execute("PRAGMA table_info(studio_prefs);").fetchall()]
        assert "note" not in cols
        val = bak_conn.execute("SELECT value FROM meta WHERE key = 'keep_me'").fetchone()
        assert val is not None and val[0] == "yes"
    finally:
        bak_conn.close()

    # Re-opening with the same migrations is a clean no-op and leaves no temp files.
    reopened = Store(db_path, migrations=extended)
    await reopened.open()
    try:
        assert await reopened.get_schema_version() == 3
    finally:
        await reopened.close()
    assert list(tmp_path.glob("*.tmp")) == []


@pytest.mark.asyncio
async def test_failed_migration_rolls_back_ddl_dml_and_version_atomically(tmp_path: Path) -> None:
    db_path = tmp_path / "rollback.db"
    base = Store(db_path)
    await base.open()
    try:
        await base.set_studio_pref("global", translation_type="subEn", author_pattern="Orig")
    finally:
        await base.close()

    async def _explode(_conn: aiosqlite.Connection) -> None:
        raise RuntimeError("boom mid-migration")

    broken = (
        *MIGRATIONS,
        Migration(
            version=2,
            name="broken_upgrade",
            statements=(
                "ALTER TABLE studio_prefs ADD COLUMN should_rollback TEXT",
                "UPDATE studio_prefs SET author_pattern = 'Mutated' WHERE scope_key = 'global'",
            ),
            fn=_explode,
        ),
    )

    failing_store = Store(db_path, migrations=broken)
    with pytest.raises(RuntimeError, match="boom mid-migration"):
        await failing_store.open()
    assert not failing_store.is_open

    # DDL, DML, and user_version must ALL be rolled back cleanly.
    check = Store(db_path)
    await check.open()
    try:
        assert await check.get_schema_version() == 1
        async with check.conn.execute("PRAGMA table_info(studio_prefs);") as cur:
            cols = [r["name"] for r in await cur.fetchall()]
        assert "should_rollback" not in cols
        pref = await check.get_studio_pref("global")
        assert pref is not None and pref["author_pattern"] == "Orig"
    finally:
        await check.close()

    assert (tmp_path / "rollback.db.bak-v1").is_file()


@pytest.mark.asyncio
async def test_disable_foreign_keys_checks_integrity_and_restores_pragma(tmp_path: Path) -> None:
    db_path = tmp_path / "fk.db"
    base = Store(db_path)
    await base.open()
    try:
        await base.upsert_subtitle_doc(
            translation_id=77,
            series_id=10,
            anilist_id=20,
            episode_id=100,
            episode_int=1,
            lang="subEn",
            quality_type="bd",
            authors="Group",
            duration_ms=10_000,
            raw_path=None,
            lines=[{"start_ms": 0, "end_ms": 1000, "style": "Default", "text": "hello"}],
        )
    finally:
        await base.close()

    # 1. A migration that violates foreign keys must fail foreign_key_check and roll back.
    bad_fk = (
        *MIGRATIONS,
        Migration(
            version=2,
            name="orphan_lines",
            statements=("DELETE FROM subtitle_docs WHERE translation_id = 77",),
            disable_foreign_keys=True,
        ),
    )
    bad_store = Store(db_path, migrations=bad_fk)
    with pytest.raises(RuntimeError, match="foreign_key_check"):
        await bad_store.open()

    # 2. A valid 12-step rebuild succeeds and leaves PRAGMA foreign_keys = ON.
    good_rebuild = (
        *MIGRATIONS,
        Migration(
            version=2,
            name="rebuild_subtitle_docs_add_tag",
            statements=(
                """
                CREATE TABLE subtitle_docs_new (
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
                    indexed_at INTEGER NOT NULL,
                    tag TEXT NOT NULL DEFAULT 'v2'
                )
                """,
                """
                INSERT INTO subtitle_docs_new(
                    translation_id, series_id, anilist_id, episode_id, episode_int,
                    lang, quality_type, authors, line_count, char_count, duration_ms,
                    raw_path, indexed_at
                )
                SELECT
                    translation_id, series_id, anilist_id, episode_id, episode_int,
                    lang, quality_type, authors, line_count, char_count, duration_ms,
                    raw_path, indexed_at
                FROM subtitle_docs
                """,
                "DROP TABLE subtitle_docs",
                "ALTER TABLE subtitle_docs_new RENAME TO subtitle_docs",
                "CREATE INDEX idx_sub_docs_series ON subtitle_docs(series_id)",
                "CREATE INDEX idx_sub_docs_anilist ON subtitle_docs(anilist_id)",
                "CREATE INDEX idx_sub_docs_lang ON subtitle_docs(lang)",
            ),
            disable_foreign_keys=True,
        ),
    )
    ok_store = Store(db_path, migrations=good_rebuild)
    await ok_store.open()
    try:
        assert await ok_store.get_schema_version() == 2
        async with ok_store.conn.execute("PRAGMA foreign_keys;") as cur:
            row = await cur.fetchone()
            assert row is not None and int(row[0]) == 1
        doc = await ok_store.get_subtitle_doc(77)
        assert doc is not None and doc["tag"] == "v2"
        lines = await ok_store.get_all_subtitle_lines(77)
        assert len(lines) == 1
    finally:
        await ok_store.close()


@pytest.mark.asyncio
async def test_downgrade_guard_refuses_newer_schema(tmp_path: Path) -> None:
    db_path = tmp_path / "future.db"
    store = Store(db_path)
    await store.open()
    try:
        await store.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 5};")
        await store.conn.commit()
    finally:
        await store.close()

    older_store = Store(db_path)
    with pytest.raises(SchemaVersionError, match="Upgrade anime365-cli"):
        await older_store.open()
    assert not older_store.is_open

    with pytest.raises(SchemaVersionError, match="Upgrade anime365-cli"):
        search_quotes_sync(db_path, "hello")


@pytest.mark.asyncio
async def test_concurrent_open_migrations_race_safely(tmp_path: Path) -> None:
    db_path = tmp_path / "race.db"
    seed = Store(db_path)
    await seed.open()
    try:
        await seed.set_meta("race", "ok")
    finally:
        await seed.close()

    v2 = (
        *MIGRATIONS,
        Migration(
            version=2,
            name="add_once_column",
            statements=("ALTER TABLE meta ADD COLUMN extra INTEGER NOT NULL DEFAULT 1",),
        ),
    )

    stores = [Store(db_path, migrations=v2) for _ in range(5)]
    try:
        await asyncio.gather(*(s.open() for s in stores))
        versions = [await s.get_schema_version() for s in stores]
        assert versions == [2] * 5
    finally:
        await asyncio.gather(*(s.close() for s in stores))

    assert (tmp_path / "race.db.bak-v1").is_file()
    assert list(tmp_path.glob("*.tmp")) == []


@pytest.mark.asyncio
async def test_invalid_migration_sequence_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="at least one"):
        await Store(tmp_path / "empty.db", migrations=()).open()

    gapped = (
        MIGRATIONS[0],
        Migration(version=3, name="skipped_v2", statements=()),
    )
    with pytest.raises(ValueError, match="Expected migration version 2"):
        await Store(tmp_path / "gap.db", migrations=gapped).open()
