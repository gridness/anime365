# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""Tests for CLI efficiency upgrades: coverage, subs --all/--path-only, prune, batch, frames."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from typer.testing import CliRunner

from anime365_cli import cli as cli_mod
from anime365_cli import watchability as watch_mod
from anime365_cli.anime365_client import AnimeListEntry
from anime365_cli.config import Settings
from anime365_cli.db import Store
from anime365_cli.runtime import AppContext
from anime365_cli.service import Anime365Service
from anime365_cli.watchability import _format_episode_ranges

runner = CliRunner()


def _make_al_entry(
    media_id: int,
    *,
    entry_id: int,
    mal_id: int | None = None,
    status: str = "CURRENT",
    progress: int = 0,
    score: int = 0,
    title: str = "Show",
) -> dict[str, Any]:
    return {
        "id": entry_id,
        "mediaId": media_id,
        "status": status,
        "progress": progress,
        "score": score,
        "repeat": 0,
        "priority": 0,
        "notes": None,
        "updatedAt": 1_700_000_000,
        "media": {
            "id": media_id,
            "idMal": mal_id,
            "episodes": 12,
            "status": "FINISHED",
            "title": {"romaji": title, "english": title},
        },
    }


def _make_a365_entry(
    series_id: int,
    status: str = "watching",
    episodes: int = 0,
    score: int = 0,
    title: str = "Show",
) -> AnimeListEntry:
    return AnimeListEntry.model_validate(
        {
            "id": series_id,
            "seriesId": series_id,
            "status": status,
            "episodes": episodes,
            "score": score,
            "rewatches": 0,
            "updatedDateTime": "2026-01-01 00:00:00",
            "series": {"id": series_id, "title": title, "type": "tv", "numberOfEpisodes": 12},
        }
    )


def _sample_ass(num_lines: int) -> str:
    header = (
        "[Script Info]\nScriptType: v4.00+\n\n"
        "[V4+ Styles]\nFormat: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,"
        "OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,"
        "Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding\n"
        "Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,"
        "100,100,0,0,1,2,2,2,10,10,10,1\n\n"
        "[Events]\nFormat: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n"
    )
    rows = []
    for i in range(num_lines):
        s_sec = i * 2
        e_sec = s_sec + 1
        sm, ss = divmod(s_sec, 60)
        em, es = divmod(e_sec, 60)
        rows.append(
            f"Dialogue: 0,0:{sm:02d}:{ss:02d}.00,0:{em:02d}:{es:02d}.00,Default,,0,0,0,,L{i}"
        )
    return header + "\n".join(rows) + "\n"


def test_format_episode_ranges() -> None:
    assert _format_episode_ranges([]) == ""
    assert _format_episode_ranges([1]) == "1"
    assert _format_episode_ranges([1, 2, 3, 5, 7, 8, 9, 9, 12]) == "1-3,5,7-9,12"


@pytest.mark.asyncio
async def test_lists_all_sync_prune_and_batch_update(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path, use_keyring=False)
    store = Store(settings.db_path)
    await store.open()
    await store.upsert_series_batch(
        [
            {"series_id": 10, "anilist_id": 100, "mal_id": 100, "title_romaji": "Synced"},
            {"series_id": 20, "anilist_id": 200, "mal_id": 200, "title_romaji": "OnlyAL"},
            {"series_id": 30, "anilist_id": 300, "mal_id": 300, "title_romaji": "OnlyA365Mapped"},
        ]
    )

    class FakeAniList:
        has_token = True

        def __init__(self) -> None:
            self.entries: dict[int, dict[str, Any]] = {
                100: _make_al_entry(
                    100, entry_id=1001, mal_id=100, status="COMPLETED", progress=12
                ),
                200: _make_al_entry(200, entry_id=1002, mal_id=200, status="PLANNING", progress=0),
                999: _make_al_entry(
                    999, entry_id=1009, mal_id=None, status="PLANNING", title="UnmappedAL"
                ),
            }
            self.deleted_entry_ids: list[int] = []
            self.saved: list[dict[str, Any]] = []

        async def get_user_lists(
            self,
            *,
            user_id: int | None = None,
            user_name: str | None = None,
            status: str | None = None,
        ) -> list[dict[str, Any]]:
            vals = list(self.entries.values())
            if status:
                vals = [e for e in vals if e["status"] == status]
            return vals

        async def get_list_entry_for_media(self, media_id: int) -> dict[str, Any] | None:
            return self.entries.get(media_id)

        async def delete_list_entry(self, entry_id: int) -> bool:
            self.deleted_entry_ids.append(entry_id)
            for mid, e in list(self.entries.items()):
                if e["id"] == entry_id:
                    del self.entries[mid]
            return True

        async def save_list_entry(self, media_id: int, **kw: Any) -> dict[str, Any]:
            self.saved.append({"media_id": media_id, **kw})
            return _make_al_entry(
                media_id,
                entry_id=2000 + media_id,
                status=kw.get("status") or "CURRENT",
                progress=kw.get("progress") or 0,
            )

        async def get_media_by_mal_ids(self, mal_ids: list[int]) -> list[dict[str, Any]]:
            return []

    class FakeA365:
        has_token = True

        def __init__(self) -> None:
            self.entries: dict[int, AnimeListEntry] = {
                10: _make_a365_entry(10, "completed", 12, 0, "Synced"),
                30: _make_a365_entry(30, "planned", 0, 0, "OnlyA365Mapped"),
                40: _make_a365_entry(40, "watching", 3, 0, "OnlyA365Unmapped"),
            }
            self.deleted_sids: list[int] = []
            self.upserted: list[int] = []

        async def get_all_my_anime_list(self, status: str | None = None) -> list[AnimeListEntry]:
            return list(self.entries.values())

        async def delete_from_my_anime_list(self, series_id: int) -> None:
            self.deleted_sids.append(series_id)
            self.entries.pop(series_id, None)

        async def upsert_my_anime_list_entry(self, series_id: int, **kw: Any) -> AnimeListEntry:
            self.upserted.append(series_id)
            e = _make_a365_entry(
                series_id,
                status=kw.get("status") or "watching",
                episodes=kw.get("episodes") or 0,
                score=kw.get("score") or 0,
            )
            self.entries[series_id] = e
            return e

        async def get_series_by_id(self, series_id: int, fields: Any = None) -> Any:
            return SimpleNamespace(id=series_id, titles=SimpleNamespace(romaji=f"S{series_id}"))

    al = FakeAniList()
    a365 = FakeA365()
    ctx = AppContext(settings=settings, store=store, a365=cast(Any, a365), anilist=cast(Any, al))
    svc = Anime365Service(ctx)

    try:
        # 1. lists --all bypasses pagination cap
        paged = await svc.get_my_lists(source="anilist", limit=1)
        assert len(paged["items"]) == 1 and paged["has_more"] is True
        full = await svc.get_my_lists(source="anilist", limit=1, fetch_all=True)
        assert len(full["items"]) == 3 and full["has_more"] is False

        # 2. sync --prune rejects bidirectional direction
        with pytest.raises(ValueError, match="one-way"):
            await svc.sync_lists(dry_run=True, direction="both", prune=True)

        # 3. sync --direction anilist_to_a365 --prune --dry-run plans deletes for mapped + unmapped
        preview = await svc.sync_lists(
            dry_run=True, direction="anilist_to_a365", prune=True, include_actions="compact"
        )
        assert preview["prune"] is True
        assert preview["summary"]["actions_by_kind"]["delete_from_a365"] == 2
        assert preview["summary"]["actions_by_kind"]["create_on_a365"] == 1
        assert a365.deleted_sids == []

        # 4. sync --direction anilist_to_a365 --prune --apply deletes both mapped & unmapped a365
        applied = await svc.sync_lists(
            dry_run=False, direction="anilist_to_a365", prune=True, include_actions="compact"
        )
        assert sorted(a365.deleted_sids) == [30, 40]
        assert applied["summary"]["unmapped_anime365"] == 0
        assert any("delete_from_a365" in line for line in applied["actions"])

        # 5. sync --direction a365_to_anilist --prune deletes mapped AniList-only, spares unmapped
        a365.entries.pop(20, None)
        al_prune = await svc.sync_lists(dry_run=False, direction="a365_to_anilist", prune=True)
        assert al_prune["summary"]["actions_by_kind"]["delete_from_anilist"] == 1
        assert al.deleted_entry_ids == [1002]
        assert 999 in al.entries  # unmapped AniList catalog gap untouched!

        # 6. batch_update_watch_progress runs many targets inside one call
        batch = await svc.batch_update_watch_progress(
            targets=[{"series_id": 10}, {"series_id": 20}],
            status="CURRENT",
            target="anime365",
            dry_run=True,
        )
        assert batch["batch"] is True
        assert batch["total"] == 2 and batch["succeeded"] == 2 and batch["failed"] == 0
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_coverage_subs_all_path_only_and_frames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(data_dir=tmp_path, use_keyring=False)
    store = Store(settings.db_path)
    await store.open()
    await store.upsert_series_batch(
        [
            {
                "series_id": 30071,
                "anilist_id": 153518,
                "mal_id": 52701,
                "title_romaji": "Dungeon Meshi",
            }
        ]
    )

    big_ass = _sample_ass(300)

    class FakeA365:
        has_token = True

        async def get_series_by_id(self, series_id: int, fields: Any = None) -> Any:
            return SimpleNamespace(
                id=series_id,
                is_airing=0,
                number_of_episodes=4,
                titles=SimpleNamespace(romaji="Dungeon Meshi", en="Dungeon Meshi", ru="Подземелье"),
                episodes=[
                    SimpleNamespace(
                        id=101, episode_int="1", episode_type="tv", episode_title="", is_active=1
                    ),
                    SimpleNamespace(
                        id=102, episode_int="2", episode_type="tv", episode_title="", is_active=1
                    ),
                    SimpleNamespace(
                        id=103, episode_int="3", episode_type="tv", episode_title="", is_active=1
                    ),
                    SimpleNamespace(
                        id=104, episode_int="4", episode_type="tv", episode_title="", is_active=1
                    ),
                ],
            )

        async def get_translations_for_episodes(self, ep_ids: list[int], **_: Any) -> list[Any]:
            trs: list[Any] = []
            for eid in ep_ids:
                ep_num = eid - 100
                # AniLibria covers all 4 eps in BD 1080p
                trs.append(
                    SimpleNamespace(
                        id=5000 + ep_num,
                        series_id=30071,
                        episode_id=eid,
                        type="subRu",
                        quality_type="bd",
                        height=1080,
                        priority=1,
                        authors_summary="AniLibria",
                        authors_list=["AniLibria"],
                        added_date_time="2026-01-01 00:00:00",
                        is_active=1,
                        url=f"https://smotret-anime.app/t/{5000 + ep_num}",
                    )
                )
                # Sanae covers eps 1, 2, 4 in TV 720p
                if ep_num in {1, 2, 4}:
                    trs.append(
                        SimpleNamespace(
                            id=6000 + ep_num,
                            series_id=30071,
                            episode_id=eid,
                            type="subRu",
                            quality_type="tv",
                            height=720,
                            priority=0,
                            authors_summary="Sanae",
                            authors_list=["Sanae"],
                            added_date_time="2026-01-01 00:00:00",
                            is_active=1,
                            url=f"https://smotret-anime.app/t/{6000 + ep_num}",
                        )
                    )
                # Raw track for frames test
                trs.append(
                    SimpleNamespace(
                        id=7000 + ep_num,
                        series_id=30071,
                        episode_id=eid,
                        type="raw",
                        quality_type="bd",
                        height=1080,
                        priority=1,
                        authors_summary="RawGroup",
                        authors_list=["RawGroup"],
                        added_date_time="2026-01-01 00:00:00",
                        is_active=1,
                        url=f"https://smotret-anime.app/t/{7000 + ep_num}",
                    )
                )
            return trs

        async def get_translation_by_id(self, tid: int) -> Any:
            return SimpleNamespace(
                id=tid,
                series_id=30071,
                episode_id=101,
                type="subRu",
                quality_type="bd",
                height=1080,
                priority=1,
                authors_summary="AniLibria",
                authors_list=["AniLibria"],
                is_active=1,
                series=SimpleNamespace(anilist_id=153518),
                episode=SimpleNamespace(id=101, episode_int="1", episode_type="tv", is_active=1),
            )

        async def fetch_subtitle_text(self, tid: int, fmt: str = "ass") -> tuple[str, str]:
            return big_ass, f"https://smotret-anime.app/translations/{fmt}/{tid}"

        def public_subtitle_url(self, tid: int, fmt: str = "ass") -> str:
            return f"https://smotret-anime.app/translations/{fmt}/{tid}?download=1"

        async def get_translation_embed(self, tid: int) -> Any:
            return SimpleNamespace(
                embed_url=f"https://smotret-anime.app/embed/{tid}",
                stream=[
                    SimpleNamespace(height=360, urls=["https://cdn.example/360.mp4?sig=x"]),
                    SimpleNamespace(height=1080, urls=["https://cdn.example/1080.mp4?sig=y"]),
                ],
            )

    ctx = AppContext(settings=settings, store=store, a365=cast(Any, FakeA365()))
    svc = Anime365Service(ctx)

    try:
        # 1. Per-author episode coverage with ranges and sample tids
        cov = await svc.get_series_coverage(series_id=30071, translation_type="subRu")
        assert cov["total_episodes"] == 4
        assert cov["sampled"] is False
        assert [a["authors"] for a in cov["authors"]] == ["AniLibria", "Sanae"]
        assert cov["authors"][0]["ranges"] == "1-4"
        assert cov["authors"][0]["coverage_pct"] == 100.0
        assert cov["authors"][0]["qualities"] == {"bd": 4}
        assert cov["authors"][0]["sample_tids"] == {"1": 5001, "3": 5003, "4": 5004}
        assert cov["authors"][1]["ranges"] == "1-2,4"
        assert cov["authors"][1]["coverage_pct"] == 75.0

        # 2. subs get --all returns all 300 lines + raw_path even in compact format
        sub_all = await svc.get_episode_subtitles(
            series_id=30071, episode_number=1, primary_lang="subRu", fetch_all=True
        )
        assert sub_all["window"]["total_lines"] == 300
        assert sub_all["window"]["end_line"] == 300
        assert sub_all["window"]["has_more"] is False
        assert sub_all["primary"]["raw_path"] is not None
        assert Path(sub_all["primary"]["raw_path"]).is_file()

        # 3. subs get standalone --tid + --path-only works without series_id/ep
        po = await svc.get_episode_subtitles(translation_id=5001, path_only=True)
        assert po["series_id"] == 30071
        assert po["episode_number"] == 1
        assert Path(po["raw_path"]).is_file()
        assert po["total_lines"] == 300

        # 4. extract_frames grid mode (lowest stream + capped <=36 frames) & single mode (1080p)
        ffmpeg_cmds: list[list[str]] = []

        class FakeProc:
            returncode = 0
            stderr = ""

        def fake_run(cmd: list[str], **_: Any) -> FakeProc:
            ffmpeg_cmds.append(list(cmd))
            Path(cmd[-1]).write_bytes(b"\xff\xd8\xff\xe0fake-img")
            return FakeProc()

        monkeypatch.setattr(watch_mod.shutil, "which", lambda _: "/usr/bin/ffmpeg")
        monkeypatch.setattr(watch_mod.subprocess, "run", fake_run)

        grid = await svc.extract_frames(
            series_id=30071,
            episode_number=1,
            start_time="02:30",
            duration_sec=60.0,
            fps=1.0,
            max_frames=36,
        )
        assert grid["mode"] == "grid"
        assert grid["height"] == 360
        assert grid["grid"]["frames"] == 36
        assert grid["grid"]["cols"] == 6 and grid["grid"]["rows"] == 6
        assert len(grid["timestamps"]) == 36
        # Capped 36/60 = 0.6fps (step 1.667s) preserves sub-second tenths accurately
        assert grid["timestamps"][:3] == ["02:30.0", "02:31.7", "02:33.3"]
        assert any("360.mp4" in arg for arg in ffmpeg_cmds[-1])
        assert any("fps=0.6:round=up" in arg and "tile=6x6" in arg for arg in ffmpeg_cmds[-1])

        # Standard whole-second 1fps grid keeps compact MM:SS timestamps
        std_grid = await svc.extract_frames(
            series_id=30071,
            episode_number=1,
            start_time="02:30",
            duration_sec=3.0,
            fps=1.0,
        )
        assert std_grid["timestamps"] == ["02:30", "02:31", "02:32"]
        assert any("fps=1:round=up" in arg for arg in ffmpeg_cmds[-1])

        still = await svc.extract_frames(
            series_id=30071, episode_number=1, start_time="02:41", single=True
        )
        assert still["mode"] == "single"
        assert still["height"] == 1080
        assert still["start_time"] == "02:41"
        assert Path(still["path"]).is_file()
        assert any("1080.mp4" in arg for arg in ffmpeg_cmds[-1])

        # High-fps grid and fractional start_time preserve tenths (no duplicate timestamps)
        hi_fps = await svc.extract_frames(
            series_id=30071,
            episode_number=1,
            start_time="06:55",
            duration_sec=5.0,
            fps=2.0,
        )
        assert hi_fps["timestamps"] == [
            "06:55.0",
            "06:55.5",
            "06:56.0",
            "06:56.5",
            "06:57.0",
            "06:57.5",
            "06:58.0",
            "06:58.5",
            "06:59.0",
            "06:59.5",
        ]
        assert hi_fps["start_time"] == "06:55"

        frac_grid = await svc.extract_frames(
            series_id=30071,
            episode_number=1,
            start_time="06:56.3",
            duration_sec=3.0,
            fps=1.0,
        )
        assert frac_grid["start_time"] == "06:56.3"
        assert frac_grid["timestamps"] == ["06:56.3", "06:57.3", "06:58.3"]

        frac_still = await svc.extract_frames(
            series_id=30071, episode_number=1, start_time="06:56.3", single=True
        )
        assert frac_still["start_time"] == "06:56.3"

        frac_clip = await svc.extract_audio_clip(
            series_id=30071, episode_number=1, start_time="06:56.3", duration_sec=5.0
        )
        assert frac_clip["start_time"] == "06:56.3"
    finally:
        await store.close()


def test_cli_new_flags_prefs_default_batch_update_and_path_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def make_ctx() -> AppContext:
        cfg = Settings(data_dir=tmp_path, use_keyring=False)
        return AppContext(settings=cfg)

    monkeypatch.setattr(cli_mod, "_create_context", make_ctx)

    # 1. Bare `anime365 prefs` defaults to `prefs list` (no longer exit code 2!)
    prefs_res = runner.invoke(cli_mod.app, ["prefs"])
    assert prefs_res.exit_code == 0
    assert json.loads(prefs_res.stdout) == {"preferences": []}

    # 2. `show --ep 1 --coverage` mutually exclusive -> exit code 2
    bad_show = runner.invoke(cli_mod.app, ["show", "--a365", "571", "--ep", "1", "--coverage"])
    assert bad_show.exit_code == 2

    # 3. `subs get --tid 5001 --path-only` prints bare path; `--json` prints metadata
    cached_ass = tmp_path / "5001.ass"
    cached_ass.write_text("[Script Info]\n", encoding="utf-8")

    async def fake_subs(self: Any, **kw: Any) -> dict[str, Any]:
        return {
            "series_id": 30071,
            "episode_number": 1,
            "translation_id": kw["translation_id"],
            "raw_path": str(cached_ass),
            "total_lines": 10,
        }

    monkeypatch.setattr(Anime365Service, "get_episode_subtitles", fake_subs)
    po = runner.invoke(cli_mod.app, ["subs", "get", "--tid", "5001", "--path-only"])
    assert po.exit_code == 0
    assert po.stdout.strip() == str(cached_ass)

    po_j = runner.invoke(cli_mod.app, ["subs", "get", "--tid", "5001", "--path-only", "--json"])
    assert po_j.exit_code == 0
    assert json.loads(po_j.stdout)["raw_path"] == str(cached_ass)

    # 4. Batch `update` supports comma-separated & repeatable IDs, validates bad inputs
    batch_calls: list[dict[str, Any]] = []

    async def fake_batch(self: Any, **kw: Any) -> dict[str, Any]:
        batch_calls.append(kw)
        return {
            "batch": True,
            "total": len(kw["targets"]),
            "succeeded": len(kw["targets"]),
            "failed": 0,
        }

    monkeypatch.setattr(Anime365Service, "batch_update_watch_progress", fake_batch)
    b1 = runner.invoke(
        cli_mod.app,
        ["update", "--a365", "10,20,30", "--delete", "--target", "anime365", "--dry-run"],
    )
    assert b1.exit_code == 0
    assert batch_calls[-1]["targets"] == [
        {"series_id": 10},
        {"series_id": 20},
        {"series_id": 30},
    ]

    b2 = runner.invoke(cli_mod.app, ["update", "--al", "1", "--al", "2", "--status", "CURRENT"])
    assert b2.exit_code == 0
    assert batch_calls[-1]["targets"] == [{"anilist_id": 1}, {"anilist_id": 2}]

    b_bad = runner.invoke(cli_mod.app, ["update", "--a365", "10,abc"])
    assert b_bad.exit_code == 2

    b_mix = runner.invoke(cli_mod.app, ["update", "--a365", "10,20", "--al", "1"])
    assert b_mix.exit_code == 2

    # 5. `clip --out` alias + `frames` command wiring
    clip_outs: list[str | None] = []

    async def fake_clip(self: Any, **kw: Any) -> dict[str, Any]:
        clip_outs.append(kw.get("output_path"))
        return {"path": kw.get("output_path") or "/tmp/a.mp3", "bytes": 12}

    async def fake_frames(self: Any, **kw: Any) -> dict[str, Any]:
        return {"mode": "single" if kw.get("single") else "grid", "path": "/tmp/f.jpg"}

    monkeypatch.setattr(Anime365Service, "extract_audio_clip", fake_clip)
    monkeypatch.setattr(Anime365Service, "extract_frames", fake_frames)

    c_out = runner.invoke(
        cli_mod.app, ["clip", "--a365", "571", "--ep", "1", "--at", "01:00", "--out", "/tmp/x.mp3"]
    )
    assert c_out.exit_code == 0
    assert clip_outs[-1] == "/tmp/x.mp3"

    fr = runner.invoke(
        cli_mod.app, ["frames", "--a365", "571", "--ep", "1", "--at", "02:30", "--single"]
    )
    assert fr.exit_code == 0
    assert json.loads(fr.stdout)["mode"] == "single"

    # 6. `schema` exposes new command and flags
    sch = runner.invoke(cli_mod.app, ["schema"])
    assert sch.exit_code == 0
    cmds = {
        c["command"]: {p["name"] for p in c["params"]} for c in json.loads(sch.stdout)["commands"]
    }
    assert "frames" in cmds
    assert {"coverage", "full_scan"} <= cmds["show"]
    assert "fetch_all" in cmds["lists"]
    assert "prune" in cmds["sync"]
    assert {"fetch_all", "path_only"} <= cmds["subs get"]
