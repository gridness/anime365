# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""Rate-limit-safe AniList GraphQL v2 async client."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import time
from typing import TYPE_CHECKING, Any

import httpx
from aiolimiter import AsyncLimiter
from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt, wait_exponential

from anime365_cli.config import Settings

if TYPE_CHECKING:
    from anime365_cli.db import Store

ANILIST_ENDPOINT = "https://graphql.anilist.co"
VIEWER_CACHE_TTL_SECONDS = 900

MEDIA_CARD_FIELDS = """
    id
    idMal
    title { romaji english native }
    format
    status
    episodes
    duration
    season
    seasonYear
    averageScore
    meanScore
    popularity
    genres
    tags { name rank isMediaSpoiler }
    studios(isMain: true) { nodes { name } }
    nextAiringEpisode { episode airingAt timeUntilAiring }
    siteUrl
"""

MEDIA_LIST_ENTRY_FIELDS = f"""
    id
    mediaId
    status
    progress
    score(format: POINT_100)
    repeat
    priority
    private
    notes
    customLists
    startedAt {{ year month day }}
    completedAt {{ year month day }}
    updatedAt
    media {{
        {MEDIA_CARD_FIELDS}
        relations {{
            edges {{
                relationType(version: 2)
                node {{
                    id
                    idMal
                    type
                    format
                    status
                    episodes
                    seasonYear
                    averageScore
                    title {{ romaji english native }}
                    siteUrl
                }}
            }}
        }}
    }}
"""


class AniListError(Exception):
    """Error raised by AniList GraphQL API or rate-limiter."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after: int | None = None,
        transient: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
        self.transient = transient


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, AniListError):
        return exc.transient
    return isinstance(exc, (httpx.TimeoutException, httpx.NetworkError))


class AniListClient:
    """Async AniList GraphQL v2 client with adaptive X-RateLimit-* throttling."""

    def __init__(
        self,
        settings: Settings,
        *,
        store: Store | None = None,
        http_client: httpx.AsyncClient | None = None,
        initial_rate_limit: int = 28,
    ) -> None:
        self.settings = settings
        self._store = store
        self._owns_http = http_client is None
        self._http = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(25.0, connect=10.0),
            headers={"User-Agent": settings.user_agent},
        )
        self._limiter = AsyncLimiter(max(initial_rate_limit, 5), 60.0)
        self._last_limit: int = 30
        self._last_remaining: int | None = None
        self._last_reset: int | None = None
        self._token_override: str | None = None
        self._viewer_cache: tuple[str, dict[str, Any]] | None = None
        self._hydrated = False

    @staticmethod
    def _token_fp(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]

    async def hydrate_state(self) -> None:
        if self._hydrated or self._store is None or not self._store.is_open:
            return
        self._hydrated = True
        rl = await self._store.get_meta_json("anilist_rate_limit")
        if rl:
            reset_ep = rl.get("reset_epoch")
            lim = rl.get("limit_per_min")
            if isinstance(lim, int) and lim >= 10 and lim != self._last_limit:
                self._last_limit = lim
                self._limiter = AsyncLimiter(max(lim - 2, 5), 60.0)
            if isinstance(reset_ep, int) and reset_ep > int(time.time()):
                self._last_reset = reset_ep
                rem = rl.get("remaining")
                if isinstance(rem, int):
                    self._last_remaining = rem

    async def _persist_rate_limit(self) -> None:
        if self._store is None or not self._store.is_open:
            return
        try:
            await self._store.set_meta_json(
                "anilist_rate_limit",
                {
                    "limit_per_min": self._last_limit,
                    "remaining": self._last_remaining,
                    "reset_epoch": self._last_reset,
                },
            )
        except Exception:
            return

    def set_token(self, token: str | None) -> None:
        self._token_override = token
        self._viewer_cache = None

    def _current_token(self) -> str | None:
        if self._token_override is not None:
            return self._token_override or None
        return self.settings.get_anilist_token()

    @property
    def has_token(self) -> bool:
        return bool(self._current_token())

    def rate_limit_status(self) -> dict[str, Any]:
        return {
            "limit_per_min": self._last_limit,
            "remaining": self._last_remaining,
            "reset_epoch": self._last_reset,
        }

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    def _adapt_rate_limit(self, headers: httpx.Headers) -> None:
        raw_limit = headers.get("x-ratelimit-limit")
        raw_rem = headers.get("x-ratelimit-remaining")
        raw_reset = headers.get("x-ratelimit-reset")
        if raw_rem and raw_rem.isdigit():
            self._last_remaining = int(raw_rem)
        if raw_reset and raw_reset.isdigit():
            self._last_reset = int(raw_reset)
        if raw_limit and raw_limit.isdigit():
            limit = int(raw_limit)
            if limit != self._last_limit and limit >= 10:
                self._last_limit = limit
                safe_rate = max(limit - 2, 5)
                self._limiter = AsyncLimiter(safe_rate, 60.0)

    async def execute(
        self,
        query: str,
        variables: dict[str, Any] | None = None,
        *,
        require_auth: bool = False,
    ) -> dict[str, Any]:
        token = self._current_token()
        if require_auth and not token:
            raise AniListError(
                "AniList OAuth token is required for this operation. "
                "Run `anime365 auth anilist` or set ANILIST_ACCESS_TOKEN.",
                status_code=401,
            )
        await self.hydrate_state()

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": self.settings.user_agent,
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"

        payload = {"query": query, "variables": variables or {}}

        async for attempt in AsyncRetrying(
            retry=retry_if_exception(_is_retryable),
            stop=stop_after_attempt(3),
            wait=wait_exponential(multiplier=1, min=1, max=15),
            reraise=True,
        ):
            with attempt:
                if (
                    self._last_remaining is not None
                    and self._last_remaining <= 1
                    and self._last_reset is not None
                ):
                    wait_s = self._last_reset - time.time()
                    if 0 < wait_s <= 15:
                        await asyncio.sleep(wait_s + 0.25)

                async with self._limiter:
                    resp = await self._http.post(ANILIST_ENDPOINT, json=payload, headers=headers)
                self._adapt_rate_limit(resp.headers)
                await self._persist_rate_limit()

                if resp.status_code == 429:
                    retry_after_raw = resp.headers.get("retry-after")
                    retry_after = (
                        int(retry_after_raw)
                        if retry_after_raw and retry_after_raw.isdigit()
                        else 10
                    )
                    if retry_after <= 20:
                        await asyncio.sleep(retry_after)
                        raise AniListError(
                            f"AniList rate-limited (HTTP 429, Retry-After={retry_after}s).",
                            status_code=429,
                            retry_after=retry_after,
                            transient=True,
                        )
                    raise AniListError(
                        f"AniList rate-limited (HTTP 429). Wait {retry_after}s before retrying.",
                        status_code=429,
                        retry_after=retry_after,
                        transient=False,
                    )

                if resp.status_code == 403:
                    raise AniListError(
                        "AniList returned HTTP 403 (service outage or blocked client).",
                        status_code=403,
                        transient=False,
                    )

                if resp.status_code >= 500:
                    raise AniListError(
                        f"AniList server error HTTP {resp.status_code}.",
                        status_code=resp.status_code,
                        transient=True,
                    )

                try:
                    body = resp.json()
                except ValueError as exc:
                    raise AniListError(
                        f"AniList returned non-JSON response (HTTP {resp.status_code}).",
                        status_code=resp.status_code,
                        transient=False,
                    ) from exc

                errors = body.get("errors")
                if errors:
                    first = errors[0]
                    msg = first.get("message", "Unknown AniList GraphQL error")
                    status = first.get("status", resp.status_code)
                    raise AniListError(msg, status_code=status, transient=False)

                return body.get("data") or {}

        raise AniListError("AniList request failed unexpectedly.")

    # ----- Viewer & Identity -----

    async def get_viewer(self, *, force_refresh: bool = False) -> dict[str, Any]:
        token = self._current_token()
        if (
            not force_refresh
            and token
            and self._viewer_cache is not None
            and self._viewer_cache[0] == token
        ):
            return self._viewer_cache[1]
        if not force_refresh and token and self._store is not None and self._store.is_open:
            cached = await self._store.get_meta_json("anilist_viewer_cache")
            if (
                cached
                and cached.get("token_fp") == self._token_fp(token)
                and int(time.time()) - int(cached.get("cached_at") or 0) < VIEWER_CACHE_TTL_SECONDS
                and isinstance(cached.get("viewer"), dict)
            ):
                viewer = cached["viewer"]
                self._viewer_cache = (token, viewer)
                return viewer
        query = """
        query {
            Viewer {
                id
                name
                siteUrl
                mediaListOptions {
                    scoreFormat
                    animeList { customLists }
                }
            }
        }
        """
        data = await self.execute(query, require_auth=True)
        viewer = data.get("Viewer")
        if not viewer:
            raise AniListError("Unable to resolve authenticated AniList Viewer.", status_code=401)
        if token:
            self._viewer_cache = (token, viewer)
            if self._store is not None and self._store.is_open:
                with contextlib.suppress(Exception):
                    await self._store.set_meta_json(
                        "anilist_viewer_cache",
                        {
                            "token_fp": self._token_fp(token),
                            "viewer": viewer,
                            "cached_at": int(time.time()),
                        },
                    )
        return viewer

    async def resolve_user_identity(
        self, *, user_name: str | None = None
    ) -> tuple[int | None, str | None]:
        """Return (user_id, user_name) from explicit arg, OAuth Viewer, or configured username."""
        if user_name:
            return None, user_name
        if self.has_token:
            viewer = await self.get_viewer()
            return int(viewer["id"]), str(viewer["name"])
        configured = self.settings.get_anilist_username()
        if configured:
            return None, configured
        raise AniListError(
            "No AniList account configured. Run `anime365 auth anilist`, "
            "pass `--anilist-user`, or set ANILIST_USERNAME.",
            status_code=401,
        )

    # ----- Lists -----

    async def get_user_lists(
        self,
        *,
        user_id: int | None = None,
        user_name: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch AniList anime lists via MediaListCollection(perChunk: 500)."""
        if user_id is None and user_name is None:
            user_id, user_name = await self.resolve_user_identity()

        query = f"""
        query($userId: Int, $userName: String, $status: MediaListStatus, $chunk: Int) {{
            MediaListCollection(
                userId: $userId,
                userName: $userName,
                type: ANIME,
                status: $status,
                forceSingleCompletedList: true,
                perChunk: 500,
                chunk: $chunk
            ) {{
                hasNextChunk
                lists {{
                    name
                    isCustomList
                    status
                    entries {{
                        {MEDIA_LIST_ENTRY_FIELDS}
                    }}
                }}
            }}
        }}
        """

        by_media_id: dict[int, dict[str, Any]] = {}
        chunk = 1
        while True:
            variables: dict[str, Any] = {"chunk": chunk}
            if user_id is not None:
                variables["userId"] = user_id
            elif user_name is not None:
                variables["userName"] = user_name
            if status is not None:
                variables["status"] = status

            data = await self.execute(query, variables)
            coll = data.get("MediaListCollection") or {}
            for lst in coll.get("lists") or []:
                is_custom = bool(lst.get("isCustomList"))
                for entry in lst.get("entries") or []:
                    mid = int(entry["mediaId"])
                    # Prefer primary status list entry over custom-list duplicate.
                    if mid not in by_media_id or not is_custom:
                        by_media_id[mid] = entry
            if not coll.get("hasNextChunk"):
                break
            chunk += 1

        return list(by_media_id.values())

    async def get_list_entry_for_media(self, media_id: int) -> dict[str, Any] | None:
        """Fetch authenticated user's single MediaList entry for media_id."""
        viewer = await self.get_viewer()
        query = """
        query($userId: Int, $mediaId: Int) {
            MediaList(userId: $userId, mediaId: $mediaId) {
                id
                mediaId
                status
                progress
                score(format: POINT_100)
                repeat
                priority
                private
                notes
                customLists
                updatedAt
            }
        }
        """
        try:
            data = await self.execute(
                query, {"userId": viewer["id"], "mediaId": media_id}, require_auth=True
            )
            return data.get("MediaList")
        except AniListError as exc:
            if exc.status_code == 404:
                return None
            raise

    async def save_list_entry(
        self,
        media_id: int,
        *,
        status: str | None = None,
        progress: int | None = None,
        score_raw: int | None = None,
        repeat: int | None = None,
        priority: int | None = None,
        private: bool | None = None,
        notes: str | None = None,
        custom_lists: list[str] | None = None,
        started_at: dict[str, int] | None = None,
        completed_at: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        """Create or update an AniList MediaList entry (always uses scoreRaw 0..100)."""
        query = """
        mutation(
            $mediaId: Int,
            $status: MediaListStatus,
            $progress: Int,
            $scoreRaw: Int,
            $repeat: Int,
            $priority: Int,
            $private: Boolean,
            $notes: String,
            $customLists: [String],
            $startedAt: FuzzyDateInput,
            $completedAt: FuzzyDateInput
        ) {
            SaveMediaListEntry(
                mediaId: $mediaId,
                status: $status,
                progress: $progress,
                scoreRaw: $scoreRaw,
                repeat: $repeat,
                priority: $priority,
                private: $private,
                notes: $notes,
                customLists: $customLists,
                startedAt: $startedAt,
                completedAt: $completedAt
            ) {
                id
                mediaId
                status
                progress
                score(format: POINT_100)
                repeat
                priority
                private
                notes
                customLists
                updatedAt
            }
        }
        """
        variables: dict[str, Any] = {"mediaId": media_id}
        if status is not None:
            variables["status"] = status
        if progress is not None:
            variables["progress"] = progress
        if score_raw is not None:
            variables["scoreRaw"] = max(0, min(100, int(score_raw)))
        if repeat is not None:
            variables["repeat"] = repeat
        if priority is not None:
            variables["priority"] = priority
        if private is not None:
            variables["private"] = private
        if notes is not None:
            variables["notes"] = notes
        if custom_lists is not None:
            variables["customLists"] = custom_lists
        if started_at is not None:
            variables["startedAt"] = started_at
        if completed_at is not None:
            variables["completedAt"] = completed_at

        data = await self.execute(query, variables, require_auth=True)
        return data["SaveMediaListEntry"]

    async def delete_list_entry(self, entry_id: int) -> bool:
        query = """
        mutation($id: Int) {
            DeleteMediaListEntry(id: $id) {
                deleted
            }
        }
        """
        data = await self.execute(query, {"id": entry_id}, require_auth=True)
        return bool((data.get("DeleteMediaListEntry") or {}).get("deleted"))

    # ----- Search, Media Details, Schedule, Stats -----

    async def search_media(
        self,
        *,
        search: str | None = None,
        season: str | None = None,
        season_year: int | None = None,
        status: str | None = None,
        media_format: str | None = None,
        genres: list[str] | None = None,
        tags: list[str] | None = None,
        min_score: int | None = None,
        sort: list[str] | None = None,
        page: int = 1,
        per_page: int = 20,
    ) -> dict[str, Any]:
        user_entry_block = (
            "mediaListEntry { status progress score(format: POINT_100) }" if self.has_token else ""
        )
        query = f"""
        query(
            $page: Int, $perPage: Int, $search: String,
            $season: MediaSeason, $seasonYear: Int, $status: MediaStatus,
            $format: MediaFormat, $genres: [String], $tags: [String],
            $minScore: Int, $sort: [MediaSort]
        ) {{
            Page(page: $page, perPage: $perPage) {{
                pageInfo {{ currentPage hasNextPage }}
                media(
                    type: ANIME,
                    search: $search,
                    season: $season,
                    seasonYear: $seasonYear,
                    status: $status,
                    format: $format,
                    genre_in: $genres,
                    tag_in: $tags,
                    averageScore_greater: $minScore,
                    sort: $sort
                ) {{
                    {MEDIA_CARD_FIELDS}
                    {user_entry_block}
                }}
            }}
        }}
        """
        variables: dict[str, Any] = {
            "page": max(1, page),
            "perPage": max(1, min(50, per_page)),
            "sort": sort or (["SEARCH_MATCH"] if search else ["POPULARITY_DESC"]),
        }
        if search:
            variables["search"] = search
        if season:
            norm = "FALL" if season.upper() == "AUTUMN" else season.upper()
            variables["season"] = norm
        if season_year is not None:
            variables["seasonYear"] = season_year
        if status:
            variables["status"] = status.upper()
        if media_format:
            variables["format"] = media_format.upper()
        if genres:
            variables["genres"] = genres
        if tags:
            variables["tags"] = tags
        if min_score is not None:
            variables["minScore"] = max(0, min_score - 1)

        data = await self.execute(query, variables)
        page_obj = data.get("Page") or {}
        page_info = page_obj.get("pageInfo") or {}
        return {
            "page": page_info.get("currentPage", page),
            "has_next_page": bool(page_info.get("hasNextPage")),
            "media": page_obj.get("media") or [],
        }

    async def get_media_details(
        self,
        *,
        media_id: int | None = None,
        mal_id: int | None = None,
        search: str | None = None,
    ) -> dict[str, Any] | None:
        user_entry_block = (
            """
            mediaListEntry {
                id status progress score(format: POINT_100)
                repeat priority notes customLists updatedAt
            }
            """
            if self.has_token
            else ""
        )
        query = f"""
        query($id: Int, $idMal: Int, $search: String) {{
            Media(type: ANIME, id: $id, idMal: $idMal, search: $search) {{
                {MEDIA_CARD_FIELDS}
                description(asHtml: false)
                source
                countryOfOrigin
                startDate {{ year month day }}
                endDate {{ year month day }}
                favourites
                {user_entry_block}
                relations {{
                    edges {{
                        relationType(version: 2)
                        node {{
                            id idMal type format status episodes seasonYear averageScore
                            title {{ romaji english native }}
                            siteUrl
                        }}
                    }}
                }}
                recommendations(sort: RATING_DESC, perPage: 8) {{
                    nodes {{
                        rating
                        mediaRecommendation {{
                            id idMal format episodes averageScore
                            title {{ romaji english }}
                            siteUrl
                        }}
                    }}
                }}
                airingSchedule(notYetAired: false, perPage: 25) {{
                    nodes {{ episode airingAt }}
                }}
            }}
        }}
        """
        variables: dict[str, Any] = {}
        if media_id is not None:
            variables["id"] = media_id
        elif mal_id is not None:
            variables["idMal"] = mal_id
        elif search:
            variables["search"] = search
        else:
            return None

        try:
            data = await self.execute(query, variables)
            return data.get("Media")
        except AniListError as exc:
            if exc.status_code == 404:
                return None
            raise

    async def get_media_batch(
        self, *, media_ids: list[int] | None = None, mal_ids: list[int] | None = None
    ) -> list[dict[str, Any]]:
        """Batch fetch media cards in chunks of 50 (rate-limit safe)."""
        query = f"""
        query($ids: [Int], $malIds: [Int]) {{
            Page(page: 1, perPage: 50) {{
                media(type: ANIME, id_in: $ids, idMal_in: $malIds) {{
                    {MEDIA_CARD_FIELDS}
                }}
            }}
        }}
        """
        results: list[dict[str, Any]] = []
        if media_ids:
            unique = sorted(set(media_ids))
            for i in range(0, len(unique), 50):
                data = await self.execute(query, {"ids": unique[i : i + 50]})
                results.extend((data.get("Page") or {}).get("media") or [])
        elif mal_ids:
            unique = sorted(set(mal_ids))
            for i in range(0, len(unique), 50):
                data = await self.execute(query, {"malIds": unique[i : i + 50]})
                results.extend((data.get("Page") or {}).get("media") or [])
        return results

    async def get_airing_schedules(
        self,
        *,
        media_ids: list[int] | None = None,
        airing_at_greater: int | None = None,
        airing_at_lesser: int | None = None,
        not_yet_aired: bool | None = None,
        per_page: int = 50,
    ) -> list[dict[str, Any]]:
        query = """
        query(
            $mediaIds: [Int], $greater: Int, $lesser: Int,
            $notYetAired: Boolean, $page: Int, $perPage: Int
        ) {
            Page(page: $page, perPage: $perPage) {
                pageInfo { hasNextPage }
                airingSchedules(
                    mediaId_in: $mediaIds,
                    airingAt_greater: $greater,
                    airingAt_lesser: $lesser,
                    notYetAired: $notYetAired,
                    sort: TIME
                ) {
                    id
                    mediaId
                    episode
                    airingAt
                    timeUntilAiring
                }
            }
        }
        """
        schedules: list[dict[str, Any]] = []
        id_chunks: list[list[int] | None] = (
            [sorted(set(media_ids))[i : i + 50] for i in range(0, len(set(media_ids)), 50)]
            if media_ids
            else [None]
        )
        for chunk in id_chunks:
            page = 1
            while page <= 5:
                variables: dict[str, Any] = {
                    "page": page,
                    "perPage": max(1, min(50, per_page)),
                }
                if chunk is not None:
                    variables["mediaIds"] = chunk
                if airing_at_greater is not None:
                    variables["greater"] = airing_at_greater
                if airing_at_lesser is not None:
                    variables["lesser"] = airing_at_lesser
                if not_yet_aired is not None:
                    variables["notYetAired"] = not_yet_aired

                data = await self.execute(query, variables)
                page_obj = data.get("Page") or {}
                schedules.extend(page_obj.get("airingSchedules") or [])
                if not (page_obj.get("pageInfo") or {}).get("hasNextPage"):
                    break
                page += 1
        return schedules

    async def get_user_statistics(
        self, *, user_id: int | None = None, user_name: str | None = None
    ) -> dict[str, Any]:
        if user_id is None and user_name is None:
            user_id, user_name = await self.resolve_user_identity()
        query = """
        query($id: Int, $name: String) {
            User(id: $id, name: $name) {
                id
                name
                siteUrl
                statistics {
                    anime {
                        count
                        meanScore
                        standardDeviation
                        minutesWatched
                        episodesWatched
                        statuses { status count minutesWatched meanScore }
                        formats { format count minutesWatched meanScore }
                        genres(sort: COUNT_DESC, limit: 15) {
                            genre count meanScore minutesWatched
                        }
                        tags(sort: COUNT_DESC, limit: 20) {
                            tag { name } count meanScore minutesWatched
                        }
                        studios(sort: COUNT_DESC, limit: 15) {
                            studio { name } count meanScore minutesWatched
                        }
                        scores(sort: MEAN_SCORE) { score count minutesWatched }
                    }
                }
            }
        }
        """
        variables: dict[str, Any] = {}
        if user_id is not None:
            variables["id"] = user_id
        if user_name is not None:
            variables["name"] = user_name
        data = await self.execute(query, variables)
        return data.get("User") or {}

    @staticmethod
    def current_epoch() -> int:
        return int(time.time())
