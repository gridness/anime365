# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""Anime365 (Smotret-Anime) async client built on anime365>=2.0.0 transport + resilient models."""

from __future__ import annotations

import html as html_mod
import json
import math
import re
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urljoin, urlparse

import httpx
from anime365 import AsyncAnime365
from anime365._core import absolutize, parse_payload
from anime365.errors import Anime365Error, Anime365NetworkError
from pydantic import BaseModel, ConfigDict, Field, field_validator
from rapidfuzz import fuzz

from anime365_cli.config import Settings

if TYPE_CHECKING:
    from anime365_cli.db import Store

NON_PROGRESS_EPISODE_TYPES = frozenset({"preview", "opening", "ending", "menu", "bonus"})
PersonalListStatus = Literal["planned", "watching", "completed", "on_hold", "dropped"]
PersonalListReadStatus = Literal[
    "planned", "watching", "completed", "on_hold", "dropped", "rewatching"
]
RU_SEASONS: dict[str, str] = {
    "winter": "Зима",
    "spring": "Весна",
    "summer": "Лето",
    "fall": "Осень",
    "autumn": "Осень",
}
TRANSLATION_COMPACT_FIELDS = (
    "id,seriesId,episodeId,type,typeKind,typeLang,qualityType,height,width,"
    "authorsSummary,authorsList,isActive,priority,addedDateTime,updatedDateTime,"
    "url,embedUrl,duration"
)
_API_MAX_PAGE_LIMIT = 1000


def _coerce_php_list(value: Any) -> Any:
    """Convert PHP sparse-array JSON objects ({'0': a, '2': b}) into ordered lists."""
    if isinstance(value, dict):
        items = sorted(
            value.items(),
            key=lambda kv: (0, int(kv[0])) if str(kv[0]).isdigit() else (1, str(kv[0])),
        )
        return [v for _, v in items]
    return value


def _coerce_php_str_list(value: Any, *, allow_none: bool) -> Any:
    if value is None:
        return None if allow_none else []
    coerced = _coerce_php_list(value)
    if isinstance(coerced, list):
        return [str(x) for x in coerced if x is not None]
    return coerced


def _empty_list_to_none(value: Any) -> Any:
    """PHP encodes empty associative arrays as [] instead of {} / null."""
    return None if value == [] else value


def author_exact_match(
    authors_summary: str | None,
    authors_list: Sequence[str] | None,
    pattern: str | None,
) -> bool:
    """Return True if pattern is a case-insensitive substring of author metadata."""
    if not pattern:
        return True
    pat = pattern.strip().lower()
    if not pat:
        return True
    hay_parts = [authors_summary or "", *(authors_list or ())]
    return pat in " ".join(hay_parts).lower()


def author_matches_text(
    authors_summary: str | None,
    authors_list: Sequence[str] | None,
    pattern: str | None,
) -> bool:
    """Match studio pattern via case-insensitive substring or length-guarded fuzzy match."""
    if not pattern:
        return True
    pat = pattern.strip().lower()
    if not pat:
        return True
    hay_parts = [authors_summary or "", *(authors_list or ())]
    hay = " ".join(hay_parts).lower()
    if pat in hay:
        return True
    # Guard fuzzy matching against reverse-substring false positives (e.g. shorter
    # 'SovetRomantica' matching pattern 'SovetRomantica & YakuSub Studio').
    if len(pat) < 4:
        return False
    min_part_len = math.ceil(len(pat) * 0.8)
    for part in hay_parts:
        p_low = part.strip().lower()
        if len(p_low) < min_part_len:
            continue
        score = fuzz.partial_ratio(pat, p_low) if len(p_low) >= len(pat) else fuzz.ratio(pat, p_low)
        if score >= 88:
            return True
    return False


class _ApiModel(BaseModel):
    """Permissive Pydantic base matching live Anime365 PHP int/float/str JSON quirks."""

    model_config = ConfigDict(
        populate_by_name=True,
        extra="ignore",
        coerce_numbers_to_str=True,
    )


class Titles(_ApiModel):
    ru: str | None = None
    romaji: str | None = None
    en: str | None = None
    ja: str | None = None


class Episode(_ApiModel):
    id: int
    series_id: int | None = Field(default=None, alias="seriesId")
    episode_full: str | None = Field(default=None, alias="episodeFull")
    episode_int: str | None = Field(default=None, alias="episodeInt")
    episode_title: str | None = Field(default=None, alias="episodeTitle")
    episode_type: str | None = Field(default=None, alias="episodeType")
    first_uploaded_date_time: str | None = Field(default=None, alias="firstUploadedDateTime")
    is_active: int | None = Field(default=1, alias="isActive")
    is_first_uploaded: int | None = Field(default=None, alias="isFirstUploaded")


class Series(_ApiModel):
    id: int
    ani_db_id: int | None = Field(default=None, alias="aniDbId")
    my_anime_list_id: int | None = Field(default=None, alias="myAnimeListId")
    anilist_id: int | None = Field(default=None, alias="anilistId")
    my_anime_list_score: str | None = Field(default=None, alias="myAnimeListScore")
    is_active: int | None = Field(default=1, alias="isActive")
    is_airing: int | None = Field(default=0, alias="isAiring")
    is_hentai: int | None = Field(default=0, alias="isHentai")
    number_of_episodes: int | None = Field(default=None, alias="numberOfEpisodes")
    season: str | None = None
    year: int | None = None
    type: str | None = None
    type_title: str | None = Field(default=None, alias="typeTitle")
    titles: Titles | None = None
    title: str | None = None
    poster_url: str | None = Field(default=None, alias="posterUrl")
    url: str | None = None
    episodes: list[Episode] | None = None

    @field_validator("titles", mode="before")
    @classmethod
    def _empty_titles_to_none(cls, v: Any) -> Any:
        return _empty_list_to_none(v)

    @field_validator("episodes", mode="before")
    @classmethod
    def _php_episodes_to_list(cls, v: Any) -> Any:
        return None if v is None else _coerce_php_list(v)


class Translation(_ApiModel):
    id: int
    added_date_time: str | None = Field(default=None, alias="addedDateTime")
    active_date_time: str | None = Field(default=None, alias="activeDateTime")
    updated_date_time: str | None = Field(default=None, alias="updatedDateTime")
    authors_list: list[str] | None = Field(default=None, alias="authorsList")
    authors_summary: str | None = Field(default=None, alias="authorsSummary")
    is_active: int | None = Field(default=1, alias="isActive")
    priority: int | None = None
    quality_type: str | None = Field(default=None, alias="qualityType")
    type: str | None = None
    type_kind: str | None = Field(default=None, alias="typeKind")
    type_lang: str | None = Field(default=None, alias="typeLang")
    title: str | None = None
    series_id: int | None = Field(default=None, alias="seriesId")
    episode_id: int | None = Field(default=None, alias="episodeId")
    url: str | None = None
    embed_url: str | None = Field(default=None, alias="embedUrl")
    width: int | None = None
    height: int | None = None
    duration: float | None = None
    episode: Episode | None = None
    series: Series | None = None

    @field_validator("authors_list", mode="before")
    @classmethod
    def _php_authors_to_list(cls, v: Any) -> Any:
        return _coerce_php_str_list(v, allow_none=True)

    @field_validator("episode", "series", mode="before")
    @classmethod
    def _empty_nested_to_none(cls, v: Any) -> Any:
        return _empty_list_to_none(v)


class StreamOption(_ApiModel):
    height: int | None = None
    urls: list[str] = Field(default_factory=list)

    @field_validator("urls", mode="before")
    @classmethod
    def _none_urls_to_list(cls, v: Any) -> Any:
        return _coerce_php_str_list(v, allow_none=False)


class DownloadOption(_ApiModel):
    height: int | None = None
    url: str = ""

    @field_validator("url", mode="before")
    @classmethod
    def _none_url_to_str(cls, v: Any) -> Any:
        return "" if v is None else v


class EmbedTranslation(_ApiModel):
    embed_url: str | None = Field(default=None, alias="embedUrl")
    subtitles_url: str | None = Field(default=None, alias="subtitlesUrl")
    subtitles_vtt_url: str | None = Field(default=None, alias="subtitlesVttUrl")
    stream: list[StreamOption] = Field(default_factory=list)
    download: list[DownloadOption] = Field(default_factory=list)

    @field_validator("stream", "download", mode="before")
    @classmethod
    def _none_media_to_list(cls, v: Any) -> Any:
        return [] if v is None else _coerce_php_list(v)


class User(_ApiModel):
    id: int | None = None
    name: str | None = None
    is_logined: bool | None = Field(default=None, alias="isLogined")
    is_premium: bool = Field(default=False, alias="isPremium")
    premium_until: str | None = Field(default=None, alias="premiumUntil")

    @field_validator("is_premium", mode="before")
    @classmethod
    def _none_premium_to_false(cls, v: Any) -> Any:
        return False if v is None else v


class AnimeListSeries(_ApiModel):
    id: int
    title: str
    poster_url: str = Field(default="", alias="posterUrl")

    @field_validator("poster_url", mode="before")
    @classmethod
    def _none_poster_to_str(cls, v: Any) -> Any:
        return "" if v is None else v


class AnimeListEntry(_ApiModel):
    id: int
    series_id: int = Field(alias="seriesId")
    status: PersonalListReadStatus
    episodes: int = 0
    score: int = 0
    comment: str | None = None
    rewatches: int = 0
    started_date_time: str | None = Field(default=None, alias="startedDateTime")
    ended_date_time: str | None = Field(default=None, alias="endedDateTime")
    updated_date_time: str = Field(default="", alias="updatedDateTime")
    series: AnimeListSeries

    @field_validator("episodes", "score", "rewatches", mode="before")
    @classmethod
    def _none_int_to_zero(cls, v: Any) -> Any:
        return 0 if v is None else v

    @field_validator("updated_date_time", mode="before")
    @classmethod
    def _none_dt_to_str(cls, v: Any) -> Any:
        return "" if v is None else v


class WatchNextDisplayDate(_ApiModel):
    kind: str
    date: str
    text: str


class WatchNextItem(_ApiModel):
    episode: Episode
    series: AnimeListSeries
    status: Literal["planned", "watching"]
    display_date: WatchNextDisplayDate = Field(alias="displayDate")


class WatchedResult(_ApiModel):
    translation_id: int = Field(alias="translationId")
    episode_id: int = Field(alias="episodeId")
    user_rate: AnimeListEntry = Field(alias="userRate")


_MOMENT_URL_RE = re.compile(
    r"/moments/(?:(?:embed|download|thumbnail)/)?(\d+)(?:[/?#.]|$)", re.IGNORECASE
)
_MOMENT_VIEW_DIV_RE = re.compile(r'<div\b[^>]*class="[^"]*\bm-moment-view\b', re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def parse_moment_id(raw: str) -> tuple[int, str | None]:
    """Parse a positive moment ID or Anime365 /moments/<id> URL into (moment_id, origin?)."""
    s = (raw or "").strip()
    if not s:
        raise ValueError("Moment ID or URL must not be empty.")
    if s.isdigit():
        mid = int(s)
        if mid <= 0:
            raise ValueError(f"Moment ID must be positive: {raw!r}")
        return mid, None
    parsed = urlparse(s)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        m = _MOMENT_URL_RE.search(parsed.path)
        if m:
            mid = int(m.group(1))
            if mid > 0:
                return mid, f"{parsed.scheme}://{parsed.netloc}".rstrip("/")
    m = _MOMENT_URL_RE.search(s)
    if m:
        mid = int(m.group(1))
        if mid > 0:
            return mid, None
    raise ValueError(
        f"Unrecognized Anime365 moment ID or URL: {raw!r} "
        "(expected numeric ID or https://smotret-anime.*/moments/<id>)."
    )


def _strip_html(raw: str) -> str:
    return _WS_RE.sub(" ", html_mod.unescape(_HTML_TAG_RE.sub(" ", raw))).strip()


def parse_moment_html(
    page_html: str,
    embed_html: str | None = None,
    *,
    moment_id: int,
    site_url: str,
) -> dict[str, Any]:
    """Parse Anime365 moment page + optional embed HTML into structured metadata."""
    site = site_url.rstrip("/")
    body = page_html.split("<body", 1)[-1]
    mv_start = _MOMENT_VIEW_DIV_RE.search(body)
    if mv_start is None:
        raise ValueError(f"Moment {moment_id} view container not found in HTML.")
    mv_tail = body[mv_start.start() :]
    end_cut = re.search(
        r'<div\b[^>]*class="[^"]*\b(?:m-block-title|m-moments-list)\b',
        mv_tail,
        re.IGNORECASE,
    )
    view_block = mv_tail[: end_cut.start()] if end_cut else mv_tail[:12_000]

    meta_name_m = re.search(
        r'<meta\b[^>]*itemprop="name"[^>]*content="([^"]+)"', view_block, re.IGNORECASE
    )
    full_title = html_mod.unescape(meta_name_m.group(1)).strip() if meta_name_m else None

    upload_m = re.search(
        r'<meta\b[^>]*itemprop="uploadDate"[^>]*content="([^"]+)"', view_block, re.IGNORECASE
    )
    upload_date = html_mod.unescape(upload_m.group(1)).strip() if upload_m else None

    title: str | None = None
    h2_m = re.search(r"<h2\b[^>]*>(.*?)</h2>", view_block, re.S | re.IGNORECASE)
    if h2_m:
        h2_text = _strip_html(h2_m.group(1))
        if "»" in h2_text:
            cand = h2_text.rsplit("»", 1)[-1].strip()
            if cand:
                title = cand
        elif h2_text:
            title = h2_text

    series_id: int | None = None
    series_title: str | None = None
    episode_id: int | None = None
    episode_number: int | None = None

    h3_m = re.search(r"<h3\b[^>]*>(.*?)</h3>", view_block, re.S | re.IGNORECASE)
    if h3_m:
        h3_html = h3_m.group(1)
        ep_link = re.search(
            r'<a\b[^>]*href="(/catalog/[^"]*?-(\d+)/([^"/]+)-(\d+))"[^>]*>(.*?)</a>',
            h3_html,
            re.S | re.IGNORECASE,
        )
        if ep_link:
            series_id = int(ep_link.group(2))
            ep_slug = ep_link.group(3)
            episode_id = int(ep_link.group(4))
            ep_text = _strip_html(ep_link.group(5))
            num_m = re.search(r"(?<![.\d])(\d+)(?![.\d])", ep_text) or re.match(
                r"(\d+)(?![.\d])", ep_slug
            )
            if num_m:
                ep_val = int(num_m.group(1))
                if ep_val > 0:
                    episode_number = ep_val

        series_link = re.search(
            r'<a\b[^>]*href="/catalog/[^"/]*?-(\d+)"[^>]*>(.*?)</a>',
            h3_html,
            re.S | re.IGNORECASE,
        )
        if series_link:
            if series_id is None:
                series_id = int(series_link.group(1))
            st_text = _strip_html(series_link.group(2))
            if st_text:
                series_title = st_text

    author_m = re.search(
        r'class="[^"]*\bm-moment-author-name\b[^"]*"[^>]*>(.*?)</span>',
        view_block,
        re.S | re.IGNORECASE,
    )
    author = _strip_html(author_m.group(1)) if author_m else None

    dl_heights = sorted(
        {
            int(h)
            for h in re.findall(
                rf"/moments/download/{moment_id}\?[^\"']*height=(\d+)",
                view_block,
                re.IGNORECASE,
            )
            if int(h) > 0
        },
        reverse=True,
    )

    video_width: int | None = None
    video_height: int | None = None
    streams: list[dict[str, Any]] = []
    if embed_html:
        vid_m = re.search(r"<video\b[^>]*>", embed_html, re.S | re.IGNORECASE)
        if vid_m:
            attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', vid_m.group(0)))
            if not full_title and attrs.get("data-title"):
                full_title = html_mod.unescape(attrs["data-title"]).strip()
            if attrs.get("data-video-width", "").isdigit():
                video_width = int(attrs["data-video-width"])
            if attrs.get("data-video-height", "").isdigit():
                video_height = int(attrs["data-video-height"])
            raw_sources = attrs.get("data-sources")
            if raw_sources:
                try:
                    parsed_sources = json.loads(html_mod.unescape(raw_sources))
                    if isinstance(parsed_sources, list):
                        for src in parsed_sources:
                            if not isinstance(src, dict):
                                continue
                            raw_urls = src.get("urls")
                            if not isinstance(raw_urls, list):
                                continue
                            try:
                                h_val = int(src.get("height") or 0)
                            except (ValueError, TypeError):
                                continue
                            urls = [str(u) for u in raw_urls if u]
                            if h_val > 0 and urls:
                                streams.append({"height": h_val, "urls": urls})
                        streams.sort(key=lambda s: int(s["height"]), reverse=True)
                except ValueError:
                    pass

    available_heights = sorted({int(s["height"]) for s in streams}, reverse=True) or dl_heights
    return {
        "moment_id": moment_id,
        "title": title or full_title,
        "full_title": full_title,
        "series_id": series_id,
        "series_title": series_title,
        "episode_id": episode_id,
        "episode_number": episode_number,
        "author": author,
        "upload_date": upload_date,
        "page_url": f"{site}/moments/{moment_id}",
        "embed_url": f"{site}/moments/embed/{moment_id}",
        "thumbnail_url": f"{site}/moments/thumbnail/{moment_id}.320x180.jpg",
        "video_width": video_width,
        "video_height": video_height,
        "download_heights": dl_heights,
        "available_heights": available_heights,
        "streams": streams,
    }


def parse_main_episode_int(episode: Episode) -> int | None:
    """Return positive whole episode number for main progress episodes, else None."""
    if episode.is_active == 0:
        return None
    ep_type = (episode.episode_type or "").lower()
    if ep_type in NON_PROGRESS_EPISODE_TYPES:
        return None
    raw = (episode.episode_int or "").strip()
    if not raw or not raw.isdigit():
        return None
    num = int(raw)
    return num if num > 0 else None


class Anime365Client:
    """High-level async Anime365 client with redirect-safe HTTP/1.1 transport."""

    def __init__(
        self,
        settings: Settings,
        *,
        store: Store | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self._store = store
        self._owns_http = http_client is None
        self._token_override: str | None = None
        # Disable HTTP/2 (avoids CDN stalls) and automatic redirects (protects access_token).
        self._http = http_client or httpx.AsyncClient(
            http2=False,
            follow_redirects=False,
            timeout=httpx.Timeout(25.0, connect=10.0),
            headers={"User-Agent": settings.user_agent},
        )
        self._sdk = self._build_sdk(list(settings.anime365_mirrors))

    def _build_sdk(self, mirrors: list[str]) -> AsyncAnime365:
        token = (
            self._token_override
            if self._token_override is not None
            else self.settings.get_anime365_token()
        )
        return AsyncAnime365(
            base_url=mirrors,
            app=self.settings.anime365_app_id,
            access_token=token or None,
            user_agent=self.settings.user_agent,
            client=self._http,
        )

    async def hydrate_mirror(self) -> None:
        if self._store is None or not self._store.is_open:
            return
        saved = await self._store.get_meta("anime365_active_mirror")
        if not saved:
            return
        mirrors = list(self.settings.anime365_mirrors)
        if saved in mirrors and mirrors[0] != saved:
            reordered = [saved, *(m for m in mirrors if m != saved)]
            self._sdk = self._build_sdk(reordered)

    async def persist_mirror(self) -> None:
        if self._store is None or not self._store.is_open:
            return
        try:
            await self._store.set_meta("anime365_active_mirror", self.active_api_url)
        except Exception:
            return

    @property
    def active_api_url(self) -> str:
        return self._sdk.active_base_url.rstrip("/")

    @property
    def active_site_url(self) -> str:
        base = self.active_api_url
        return base[:-4] if base.endswith("/api") else base

    def refresh_token_from_settings(self) -> None:
        if self._token_override is not None:
            self._sdk.access_token = self._token_override or None
        else:
            self._sdk.access_token = self.settings.get_anime365_token()

    def set_token(self, token: str | None) -> None:
        self._token_override = token
        self._sdk.access_token = token or None

    @property
    def has_token(self) -> bool:
        self.refresh_token_from_settings()
        return bool(self._sdk.access_token)

    async def aclose(self) -> None:
        await self.persist_mirror()
        await self._sdk.aclose()
        if self._owns_http:
            await self._http.aclose()

    def _require_token(self) -> str:
        self.refresh_token_from_settings()
        if not self._sdk.access_token:
            raise Anime365Error(
                401,
                "Anime365 access_token is not configured. Run `anime365 auth anime365` "
                "or set ANIME365_ACCESS_TOKEN.",
            )
        return self._sdk.access_token

    # ----- Auth & User -----

    async def login(self, email: str, password: str) -> str:
        token = await self._sdk.login(email, password)
        self.set_token(token)
        return token

    async def get_me(self) -> User:
        self._require_token()
        user = User.model_validate(await self._sdk.request("/me"))
        if user.is_logined is False or user.id is None:
            raise Anime365Error(
                401,
                "Anime365 rejected access_token (isLogined=false). "
                "Re-authenticate with `anime365 auth anime365`.",
            )
        return user

    async def get_dictionaries(self) -> dict[str, Any]:
        data = await self._sdk.request("/dictionaries")
        return data if isinstance(data, dict) else {}

    # ----- Catalog & Releases -----

    async def search_series(
        self,
        *,
        query: str | None = None,
        chips: str | None = None,
        my_anime_list_id: int | None = None,
        is_airing: Literal[0, 1] | None = None,
        is_active: Literal[0, 1] | None = None,
        series_type: str | None = None,
        year: int | None = None,
        season: str | None = None,
        limit: int = 20,
        offset: int = 0,
        fields: list[str] | None = None,
    ) -> list[Series]:
        self.refresh_token_from_settings()
        # Anime365 /series?season= matches exact Russian "<Сезон> <Год>" (e.g. "Осень 2023").
        norm_season: str | None = None
        if season:
            clean_s = season.strip()
            ru_name = RU_SEASONS.get(clean_s.lower())
            if ru_name is not None:
                if year is not None:
                    norm_season = f"{ru_name} {year}"
            else:
                norm_season = clean_s
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if chips:
            params["chips"] = chips
        elif query:
            params["query"] = query
        if my_anime_list_id is not None:
            params["myAnimeListId"] = my_anime_list_id
        if is_airing is not None:
            params["isAiring"] = is_airing
        if is_active is not None:
            params["isActive"] = is_active
        if series_type:
            params["type"] = series_type
        if year is not None:
            params["year"] = year
        if norm_season:
            params["season"] = norm_season
        if fields:
            params["fields"] = ",".join(fields)
        data = _coerce_php_list(await self._sdk.request("/series", params))
        if not isinstance(data, list):
            return []
        return [Series.model_validate(item) for item in data]

    async def get_series_by_id(self, series_id: int, *, fields: list[str] | None = None) -> Series:
        self.refresh_token_from_settings()
        params = {"fields": ",".join(fields)} if fields else None
        data = await self._sdk.request(f"/series/{series_id}", params)
        return Series.model_validate(data)

    async def get_episode_by_id(
        self, episode_id: int, *, fields: list[str] | None = None
    ) -> Episode:
        self.refresh_token_from_settings()
        params = {"fields": ",".join(fields)} if fields else None
        data = await self._sdk.request(f"/episodes/{episode_id}", params)
        return Episode.model_validate(data)

    async def get_translation_by_id(
        self, translation_id: int, *, fields: list[str] | None = None
    ) -> Translation:
        self.refresh_token_from_settings()
        params = {"fields": ",".join(fields)} if fields else None
        data = await self._sdk.request(f"/translations/{translation_id}", params)
        return Translation.model_validate(data)

    async def get_translations(
        self,
        *,
        feed: Literal["recent", "id", "all"] | None = None,
        after_id: int | None = None,
        series_id: int | None = None,
        episode_id: int | None = None,
        translation_type: str | None = None,
        quality_type: str | None = None,
        is_active: Literal[0, 1] | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Translation]:
        self.refresh_token_from_settings()
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if feed:
            params["feed"] = feed
        if after_id is not None:
            params["afterId"] = after_id
        if series_id is not None:
            params["seriesId"] = series_id
        if episode_id is not None:
            params["episodeId"] = episode_id
        if translation_type:
            params["type"] = translation_type
        if quality_type:
            params["qualityType"] = quality_type
        if is_active is not None:
            params["isActive"] = is_active
        data = _coerce_php_list(await self._sdk.request("/translations", params))
        if not isinstance(data, list):
            return []
        return [Translation.model_validate(item) for item in data]

    async def get_translation_embed(self, translation_id: int) -> EmbedTranslation:
        self._require_token()
        data = await self._sdk.request(f"/translations/embed/{translation_id}")
        embed = EmbedTranslation.model_validate(data)
        site = self.active_site_url + "/"
        if embed.subtitles_url:
            embed.subtitles_url = absolutize(site, embed.subtitles_url)
        if embed.subtitles_vtt_url:
            embed.subtitles_vtt_url = absolutize(site, embed.subtitles_vtt_url)
        return embed

    async def _request_array_params(self, path: str, params: list[tuple[str, str]]) -> Any:
        """Issue GET with PHP-style repeated array params (`key[]=v1&key[]=v2`)."""
        self.refresh_token_from_settings()
        query = list(params)
        if self._sdk.access_token:
            query.append(("access_token", self._sdk.access_token))

        last_err: Exception | None = None
        for mirror in self._sdk._mirror_order():
            url = f"{mirror}{path}"
            try:
                resp = await self._http.get(
                    url,
                    params=tuple(query),
                    headers={"User-Agent": self.settings.user_agent},
                )
                if 300 <= resp.status_code < 400:
                    last_err = Anime365NetworkError(
                        f"{mirror} redirected (HTTP {resp.status_code}); refusing to forward token"
                    )
                    continue
                if resp.status_code >= 500:
                    last_err = Anime365NetworkError(f"{mirror} returned HTTP {resp.status_code}")
                    continue
                parsed = parse_payload(resp.json())
                if mirror in self._sdk._mirrors:
                    self._sdk._active_mirror_index = self._sdk._mirrors.index(mirror)
                return parsed
            except (httpx.HTTPError, ValueError) as exc:
                last_err = exc
                continue
        raise Anime365NetworkError(f"All Anime365 mirrors failed for {path}: {last_err}")

    async def get_series_by_mal_ids(self, mal_ids: list[int]) -> list[Series]:
        """Bulk-fetch series via PHP `myAnimeListId[]` (chunks of 50, paginated)."""
        if not mal_ids:
            return []
        unique = sorted(set(mal_ids))
        results: list[Series] = []
        seen_ids: set[int] = set()
        for i in range(0, len(unique), 50):
            chunk = unique[i : i + 50]
            offset = 0
            while True:
                params = [("myAnimeListId[]", str(mid)) for mid in chunk]
                params.append(("limit", str(_API_MAX_PAGE_LIMIT)))
                if offset > 0:
                    params.append(("offset", str(offset)))
                data = _coerce_php_list(await self._request_array_params("/series", params))
                if not isinstance(data, list) or not data:
                    break
                for item in data:
                    series = Series.model_validate(item)
                    if int(series.id) not in seen_ids:
                        seen_ids.add(int(series.id))
                        results.append(series)
                if len(data) < _API_MAX_PAGE_LIMIT:
                    break
                offset += len(data)
        return results

    async def get_translations_for_episodes(
        self,
        episode_ids: list[int],
        *,
        is_active: int = 1,
        translation_type: str | None = None,
        quality_type: str | None = None,
        chunk_size: int = 30,
        fields: str | None = TRANSLATION_COMPACT_FIELDS,
    ) -> list[Translation]:
        """Bulk-fetch compact translations via `episodeId[]` with 1000-row pagination."""
        if not episode_ids:
            return []
        unique = sorted(set(episode_ids))
        results: list[Translation] = []
        seen_ids: set[int] = set()
        for i in range(0, len(unique), chunk_size):
            chunk = unique[i : i + chunk_size]
            offset = 0
            while True:
                params = [("episodeId[]", str(eid)) for eid in chunk]
                params.append(("isActive", str(is_active)))
                if translation_type:
                    params.append(("type", translation_type))
                if quality_type:
                    params.append(("qualityType", quality_type))
                params.append(("limit", str(_API_MAX_PAGE_LIMIT)))
                if offset > 0:
                    params.append(("offset", str(offset)))
                if fields:
                    params.append(("fields", fields))
                data = _coerce_php_list(await self._request_array_params("/translations", params))
                if not isinstance(data, list) or not data:
                    break
                for item in data:
                    tr = Translation.model_validate(item)
                    if int(tr.id) not in seen_ids:
                        seen_ids.add(int(tr.id))
                        results.append(tr)
                if len(data) < _API_MAX_PAGE_LIMIT:
                    break
                offset += len(data)
        return results

    async def fetch_catalog_page(
        self, *, after_id: int = 0, limit: int = 1000
    ) -> list[dict[str, Any]]:
        """Fetch one minimal catalog page via `order=id&afterId=...` for local ID mirror."""
        self.refresh_token_from_settings()
        fields = (
            "id,anilistId,myAnimeListId,aniDbId,titles,type,"
            "numberOfEpisodes,isAiring,isActive,year,season,url"
        )
        data = _coerce_php_list(
            await self._sdk.request(
                "/series",
                {
                    "order": "id",
                    "afterId": after_id,
                    "limit": limit,
                    "fields": fields,
                },
            )
        )
        if not isinstance(data, list):
            return []
        rows: list[dict[str, Any]] = []
        for item in data:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            raw_titles = item.get("titles")
            titles = raw_titles if isinstance(raw_titles, dict) else {}
            rows.append(
                {
                    "series_id": int(item["id"]),
                    "anilist_id": int(item["anilistId"]) if item.get("anilistId") else None,
                    "mal_id": int(item["myAnimeListId"]) if item.get("myAnimeListId") else None,
                    "anidb_id": int(item["aniDbId"]) if item.get("aniDbId") else None,
                    "title_romaji": titles.get("romaji"),
                    "title_ru": titles.get("ru"),
                    "title_en": titles.get("en"),
                    "series_type": item.get("type"),
                    "episodes_count": item.get("numberOfEpisodes"),
                    "is_airing": item.get("isAiring"),
                    "is_active": item.get("isActive"),
                    "year": item.get("year"),
                    "season": item.get("season"),
                    "url": item.get("url"),
                }
            )
        return rows

    # ----- Public Softsub Downloads (No Auth / No Subscription Needed!) -----

    def public_subtitle_url(self, translation_id: int, fmt: Literal["ass", "vtt"] = "ass") -> str:
        suffix = (
            f"/translations/ass/{translation_id}?download=1"
            if fmt == "ass"
            else f"/translations/vtt/{translation_id}"
        )
        return urljoin(self.active_site_url + "/", suffix.lstrip("/"))

    async def fetch_subtitle_text(
        self, translation_id: int, *, fmt: Literal["ass", "vtt"] = "ass"
    ) -> tuple[str, str]:
        """Download public .ass or .vtt text anonymously (never sends access_token)."""
        last_err: Exception | None = None
        for mirror in self._sdk._mirror_order():
            site = mirror[:-4] if mirror.endswith("/api") else mirror
            path = (
                f"/translations/ass/{translation_id}?download=1"
                if fmt == "ass"
                else f"/translations/vtt/{translation_id}"
            )
            url = f"{site}{path}"
            try:
                resp = await self._http.get(
                    url,
                    headers={"User-Agent": self.settings.user_agent},
                    follow_redirects=True,
                )
                if resp.status_code == 404:
                    raise Anime365Error(
                        404,
                        f"No downloadable {fmt.upper()} softsubs for translation {translation_id} "
                        "(likely hardsub or voice-only track).",
                    )
                if resp.status_code >= 500:
                    last_err = Anime365NetworkError(f"{site} returned HTTP {resp.status_code}")
                    continue
                if resp.status_code != 200:
                    raise Anime365Error(
                        resp.status_code,
                        f"Failed to download {fmt.upper()} subtitles (HTTP {resp.status_code}).",
                    )
                text = resp.text
                if text.lstrip().startswith("<!DOCTYPE") or text.lstrip().startswith("<html"):
                    last_err = Anime365NetworkError(f"{site} returned HTML instead of {fmt}")
                    continue
                return text, url
            except httpx.HTTPError as exc:
                last_err = exc
                continue
        raise Anime365NetworkError(
            f"Failed downloading {fmt} for translation {translation_id}: {last_err}"
        )

    async def get_moment(
        self,
        moment_id: int,
        *,
        preferred_origin: str | None = None,
        fetch_embed: bool = True,
    ) -> dict[str, Any]:
        """Fetch public Anime365 moment page (+ optional embed) across configured mirrors."""
        sites: list[str] = []
        for mirror in self._sdk._mirror_order():
            site = (mirror[:-4] if mirror.endswith("/api") else mirror).rstrip("/")
            if site not in sites:
                sites.append(site)
        if preferred_origin:
            pref = preferred_origin.rstrip("/")
            if pref in sites:
                sites = [pref, *(s for s in sites if s != pref)]

        last_err: Exception | None = None
        for site in sites:
            page_url = f"{site}/moments/{moment_id}"
            try:
                resp = await self._http.get(
                    page_url,
                    headers={"User-Agent": self.settings.user_agent},
                    follow_redirects=True,
                )
                if resp.status_code == 404:
                    raise Anime365Error(404, f"Moment {moment_id} not found.")
                if resp.status_code != 200:
                    last_err = Anime365NetworkError(f"{site} returned HTTP {resp.status_code}")
                    continue
                final_url = str(resp.url)
                if "/users/login" in final_url:
                    last_err = Anime365NetworkError(f"{site} redirected moment page to login")
                    continue
                page_html = resp.text
                body = page_html.split("<body", 1)[-1]
                if _MOMENT_VIEW_DIV_RE.search(body) is None:
                    last_err = Anime365NetworkError(f"{site} did not serve a moment view page")
                    continue

                embed_html: str | None = None
                if fetch_embed:
                    try:
                        emb_resp = await self._http.get(
                            f"{site}/moments/embed/{moment_id}",
                            headers={
                                "User-Agent": self.settings.user_agent,
                                "Referer": page_url,
                            },
                            follow_redirects=True,
                        )
                        if emb_resp.status_code == 200 and "/users/login" not in str(emb_resp.url):
                            embed_html = emb_resp.text
                    except httpx.HTTPError:
                        embed_html = None

                return parse_moment_html(
                    page_html,
                    embed_html,
                    moment_id=moment_id,
                    site_url=site,
                )
            except Anime365Error:
                raise
            except httpx.HTTPError as exc:
                last_err = exc
                continue
        raise Anime365NetworkError(f"Failed fetching moment {moment_id}: {last_err}")

    # ----- Late-2026 Personal List REST API (/api/me/*) -----

    async def get_my_anime_list(
        self,
        *,
        status: PersonalListReadStatus | None = None,
        series_id: int | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[AnimeListEntry]:
        self._require_token()
        params: dict[str, Any] = {"limit": min(max(limit, 1), 100), "offset": max(offset, 0)}
        if status is not None:
            params["status"] = status
        if series_id is not None:
            params["seriesId"] = series_id
        data = _coerce_php_list(await self._sdk.request("/me/anime-list", params))
        if not isinstance(data, list):
            return []
        return [AnimeListEntry.model_validate(item) for item in data]

    async def get_all_my_anime_list(
        self, *, status: PersonalListReadStatus | None = None
    ) -> list[AnimeListEntry]:
        """Paginate all entries in Anime365 personal list (max 100/page)."""
        all_entries: list[AnimeListEntry] = []
        offset = 0
        while True:
            page = await self.get_my_anime_list(status=status, limit=100, offset=offset)
            all_entries.extend(page)
            if len(page) < 100:
                break
            offset += 100
        return all_entries

    async def get_my_anime_list_entry(self, series_id: int) -> AnimeListEntry | None:
        self._require_token()
        try:
            data = await self._sdk.request(f"/me/anime-list/{series_id}")
        except Anime365Error as exc:
            if exc.code == 404:
                return None
            raise
        return AnimeListEntry.model_validate(data)

    async def add_to_my_anime_list(
        self,
        series_id: int,
        *,
        status: PersonalListStatus | None = None,
        episodes: int | None = None,
        score: int | None = None,
        comment: str | None = None,
    ) -> AnimeListEntry:
        self._require_token()
        body: dict[str, Any] = {"seriesId": series_id}
        if status is not None:
            body["status"] = status
        if episodes is not None:
            body["episodes"] = episodes
        if score is not None:
            body["score"] = score
        if comment is not None:
            body["comment"] = comment
        data = await self._sdk.request("/me/anime-list", method="POST", json=body)
        return AnimeListEntry.model_validate(data)

    async def update_my_anime_list_entry(
        self,
        series_id: int,
        *,
        status: PersonalListStatus | None = None,
        episodes: int | None = None,
        score: int | None = None,
        comment: str | None = None,
    ) -> AnimeListEntry:
        self._require_token()
        body: dict[str, Any] = {}
        if status is not None:
            body["status"] = status
        if episodes is not None:
            body["episodes"] = episodes
        if score is not None:
            body["score"] = score
        if comment is not None:
            body["comment"] = comment
        data = await self._sdk.request(f"/me/anime-list/{series_id}", method="PATCH", json=body)
        return AnimeListEntry.model_validate(data)

    async def upsert_my_anime_list_entry(
        self,
        series_id: int,
        *,
        status: PersonalListStatus | None = None,
        episodes: int | None = None,
        score: int | None = None,
        comment: str | None = None,
    ) -> AnimeListEntry:
        """Create or update an entry seamlessly (handles 409 Conflict -> PATCH)."""
        try:
            return await self.update_my_anime_list_entry(
                series_id, status=status, episodes=episodes, score=score, comment=comment
            )
        except Anime365Error as exc:
            if exc.code != 404:
                raise
        try:
            create_status: PersonalListStatus = (
                status if status is not None else ("watching" if (episodes or 0) > 0 else "planned")
            )
            return await self.add_to_my_anime_list(
                series_id, status=create_status, episodes=episodes, score=score, comment=comment
            )
        except Anime365Error as exc:
            if exc.code == 409:
                return await self.update_my_anime_list_entry(
                    series_id, status=status, episodes=episodes, score=score, comment=comment
                )
            raise

    async def delete_from_my_anime_list(self, series_id: int) -> bool:
        self._require_token()
        await self._sdk.request(f"/me/anime-list/{series_id}", method="DELETE")
        return True

    async def get_watch_next(self, *, limit: int = 30, offset: int = 0) -> list[WatchNextItem]:
        self._require_token()
        data = _coerce_php_list(
            await self._sdk.request(
                "/me/watch-next",
                {"limit": min(max(limit, 1), 100), "offset": max(offset, 0)},
            )
        )
        if not isinstance(data, list):
            return []
        return [WatchNextItem.model_validate(item) for item in data]

    async def mark_translation_watched(self, translation_id: int) -> WatchedResult:
        self._require_token()
        data = await self._sdk.request(f"/translations/{translation_id}/watched", method="POST")
        return WatchedResult.model_validate(data)
