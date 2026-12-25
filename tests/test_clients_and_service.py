# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""Tests for HTTP clients (respx), token safety, and Anime365Service wiring."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from anime365_cli.anilist_client import ANILIST_ENDPOINT, AniListClient
from anime365_cli.anime365_client import Anime365Client
from anime365_cli.config import Settings
from anime365_cli.db import Store
from anime365_cli.runtime import AppContext
from anime365_cli.service import Anime365Service, ValidationError


@pytest.mark.asyncio
@respx.mock
async def test_anilist_client_adapts_rate_limit_and_uses_score_raw(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path,
        use_keyring=False,
        _anilist_token_override="fake-jwt-token",
    )
    route = respx.post(ANILIST_ENDPOINT).mock(
        return_value=httpx.Response(
            200,
            headers={
                "X-RateLimit-Limit": "30",
                "X-RateLimit-Remaining": "29",
                "X-RateLimit-Reset": "1800000000",
            },
            json={
                "data": {
                    "SaveMediaListEntry": {
                        "id": 1,
                        "mediaId": 154587,
                        "status": "CURRENT",
                        "progress": 5,
                        "score": 85,
                        "repeat": 0,
                        "priority": 0,
                        "private": False,
                        "notes": None,
                        "customLists": {},
                        "updatedAt": 1700000001,
                    }
                }
            },
        )
    )
    client = AniListClient(settings)
    try:
        saved = await client.save_list_entry(154587, status="CURRENT", progress=5, score_raw=85)
        assert saved["progress"] == 5
        assert client.rate_limit_status()["limit_per_min"] == 30
        assert client.rate_limit_status()["remaining"] == 29
        req_body = route.calls[0].request.content.decode()
        assert '"scoreRaw":85' in req_body or '"scoreRaw": 85' in req_body
    finally:
        await client.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_anime365_client_public_subs_never_leak_token_and_upsert_handles_404(
    tmp_path: Path,
) -> None:
    settings = Settings(
        data_dir=tmp_path,
        use_keyring=False,
        anime365_mirrors=("https://smotret-anime.org/api",),
        _anime365_token_override="super-secret-token",
    )

    sub_route = respx.get("https://smotret-anime.org/translations/ass/777?download=1").mock(
        return_value=httpx.Response(
            200,
            text="[Script Info]\n[Events]\nDialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hi",
        )
    )
    respx.patch("https://smotret-anime.org/api/me/anime-list/30414").mock(
        return_value=httpx.Response(404, json={"error": {"code": 404, "message": "Not found"}})
    )
    respx.post("https://smotret-anime.org/api/me/anime-list").mock(
        return_value=httpx.Response(
            201,
            json={
                "data": {
                    "id": 99,
                    "seriesId": 30414,
                    "status": "watching",
                    "episodes": 3,
                    "score": 9,
                    "comment": None,
                    "rewatches": 0,
                    "startedDateTime": None,
                    "endedDateTime": None,
                    "updatedDateTime": "2026-12-25T12:00:00Z",
                    "series": {"id": 30414, "title": "Frieren", "posterUrl": ""},
                }
            },
        )
    )

    client = Anime365Client(settings)
    try:
        # Public subtitle download must NOT include access_token!
        text, _ = await client.fetch_subtitle_text(777, fmt="ass")
        assert "Dialogue:" in text
        assert "super-secret-token" not in str(sub_route.calls[0].request.url)

        # Upsert falls back 404 PATCH -> POST seamlessly.
        entry = await client.upsert_my_anime_list_entry(
            30414, status="watching", episodes=3, score=9
        )
        assert entry.series_id == 30414
        assert entry.episodes == 3
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_service_layer_executes_locally_and_validates_inputs(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path,
        use_keyring=False,
        _anime365_token_override="",
        _anilist_token_override="",
    )
    store = Store(settings.db_path)
    ctx = AppContext(settings=settings, store=store)
    svc = Anime365Service(ctx)

    try:
        st = await svc.status()
        assert "anime365" in st and "anilist" in st and "paths" in st
        assert "recent_sync_events" not in st

        st_audit = await svc.status(include_audit=True)
        assert "recent_sync_events" in st_audit

        saved = await svc.manage_studio_preferences(
            action="set",
            scope="global",
            translation_type="subRu",
            author_pattern="YakuSub",
            quality_type="bd",
            min_height=1080,
        )
        assert saved["saved"]["author_pattern"] == "YakuSub"

        listed = await svc.manage_studio_preferences(action="list")
        assert len(listed["preferences"]) == 1

        quotes = await svc.search_quotes(query="nonexistent")
        assert quotes["total"] == 0
        assert "series" in quotes and "translations" in quotes

        # Invalid studio pref scope raises ValidationError (exit code 2).
        with pytest.raises(ValidationError, match="Invalid scope") as exc_info:
            await svc.manage_studio_preferences(
                action="set", scope="154587", translation_type="subRu"
            )
        assert exc_info.value.exit_code == 2
    finally:
        await ctx.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_anilist_stats_sort_enum_viewer_cache_and_schedule_chunking(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path,
        use_keyring=False,
        _anilist_token_override="fake-jwt",
    )
    calls: list[str] = []

    def responder(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        calls.append(body)
        if "Viewer" in body:
            return httpx.Response(200, json={"data": {"Viewer": {"id": 7, "name": "gridness"}}})
        if "statistics" in body:
            assert "scores(sort: MEAN_SCORE)" in body
            assert "scores(sort: SCORE)" not in body
            return httpx.Response(
                200,
                json={"data": {"User": {"id": 7, "name": "gridness", "statistics": {"anime": {}}}}},
            )
        if "airingSchedules" in body:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "Page": {
                            "pageInfo": {"hasNextPage": False},
                            "airingSchedules": [
                                {"id": 1, "mediaId": 1, "episode": 1, "airingAt": 1000}
                            ],
                        }
                    }
                },
            )
        return httpx.Response(200, json={"data": {}})

    respx.post(ANILIST_ENDPOINT).mock(side_effect=responder)
    client = AniListClient(settings)
    try:
        v1 = await client.get_viewer()
        v2 = await client.get_viewer()
        assert v1["id"] == v2["id"] == 7
        assert sum(1 for c in calls if "Viewer" in c) == 1

        await client.get_viewer(force_refresh=True)
        assert sum(1 for c in calls if "Viewer" in c) == 2

        user = await client.get_user_statistics()
        assert user["name"] == "gridness"

        # 65 media IDs must be split across 2 requests (50 + 15).
        scheds = await client.get_airing_schedules(media_ids=list(range(1, 66)))
        assert len(scheds) == 2
        assert sum(1 for c in calls if "airingSchedules" in c) == 2
    finally:
        await client.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_anime365_russian_season_compact_fields_null_models_and_upsert_default_status(
    tmp_path: Path,
) -> None:
    settings = Settings(
        data_dir=tmp_path,
        use_keyring=False,
        anime365_mirrors=("https://smotret-anime.app/api",),
        _anime365_token_override="tok",
    )
    series_route = respx.get("https://smotret-anime.app/api/series").mock(
        return_value=httpx.Response(200, json={"data": []})
    )
    tr_route = respx.get("https://smotret-anime.app/api/translations").mock(
        return_value=httpx.Response(200, json={"data": []})
    )
    respx.get("https://smotret-anime.app/api/translations/embed/55").mock(
        return_value=httpx.Response(
            200,
            json={"data": {"embedUrl": None, "stream": None, "download": None}},
        )
    )
    respx.patch("https://smotret-anime.app/api/me/anime-list/30414").mock(
        return_value=httpx.Response(404, json={"error": {"code": 404, "message": "Not found"}})
    )
    post_route = respx.post("https://smotret-anime.app/api/me/anime-list").mock(
        return_value=httpx.Response(
            201,
            json={
                "data": {
                    "id": 1,
                    "seriesId": 30414,
                    "status": "watching",
                    "episodes": 5,
                    "score": None,
                    "updatedDateTime": None,
                    "series": {"id": 30414, "title": "Frieren", "posterUrl": None},
                }
            },
        )
    )

    client = Anime365Client(settings)
    try:
        await client.search_series(season="FALL", year=2023)
        assert series_route.calls[0].request.url.params.get("season") == "Осень 2023"

        await client.get_translations_for_episodes([101, 102])
        fields_param = tr_route.calls[0].request.url.params.get("fields") or ""
        assert "authorsSummary" in fields_param
        assert "series," not in fields_param

        embed = await client.get_translation_embed(55)
        assert embed.stream == [] and embed.download == []

        entry = await client.upsert_my_anime_list_entry(30414, episodes=5)
        assert entry.status == "watching"
        assert entry.score == 0
        assert entry.series.poster_url == ""
        assert '"status": "watching"' in post_route.calls[0].request.content.decode() or (
            '"status":"watching"' in post_route.calls[0].request.content.decode()
        )
    finally:
        await client.aclose()
