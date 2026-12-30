# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""AI-first Typer CLI for Anime365 (Smotret-Anime) and AniList."""

from __future__ import annotations

import asyncio
import getpass
import json
import os
import plistlib
import shutil
import subprocess
import sys
import threading
import webbrowser
from collections.abc import Callable, Coroutine
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Annotated, Any, Literal, get_args, get_origin
from urllib.parse import urlencode, urlparse

import typer

from anime365_cli import __version__
from anime365_cli.cli_output import (
    EXIT_CODE_DOCS,
    EXIT_NOT_FOUND,
    EXIT_USAGE,
    emit,
    emit_error,
    format_ms_compact,
    format_quotes_compact,
    render_anki_mine_text,
    render_difficulty_text,
    render_index_refresh_text,
    render_lists_text,
    render_media_capture_text,
    render_moment_text,
    render_plan_text,
    render_play_text,
    render_prefs_text,
    render_quotes_text,
    render_search_text,
    render_show_text,
    render_skill_text,
    render_status_text,
    render_subs_audit_text,
    render_subs_index_text,
    render_subs_text,
    render_sync_text,
    render_update_text,
    render_watch_stats_text,
)

LAUNCHD_LABEL = "io.gridness.anime365.sync"
LAUNCHD_PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"

OAUTH_CALLBACK_HTML = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>anime365 AniList Auth</title></head>
<body style="font-family:-apple-system,sans-serif;max-width:520px;margin:60px auto;padding:0 20px;">
  <h2 id="title">Completing AniList sign-in...</h2>
  <p id="msg">Capturing OAuth token and handing it to anime365.</p>
  <script>
    (async () => {
      const hash = new URLSearchParams(window.location.hash.replace(/^#/, ""));
      const token = hash.get("access_token");
      const err = hash.get("error") || new URLSearchParams(window.location.search).get("error");
      if (err) {
        document.getElementById("title").textContent = "AniList sign-in failed";
        document.getElementById("msg").textContent = err;
        return;
      }
      if (!token) {
        document.getElementById("title").textContent = "No token found";
        document.getElementById("msg").textContent = "Missing #access_token in redirect URL.";
        return;
      }
      const resp = await fetch("/token", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({access_token: token}),
      });
      if (resp.ok) {
        document.getElementById("title").textContent = "AniList connected!";
        document.getElementById("msg").textContent = "Token stored. You can close this tab.";
      } else {
        document.getElementById("title").textContent = "Failed to save token";
        document.getElementById("msg").textContent = await resp.text();
      }
    })();
  </script>
</body>
</html>
"""


def _make_app(help_text: str, *, no_args_is_help: bool = True) -> typer.Typer:
    return typer.Typer(
        help=help_text,
        no_args_is_help=no_args_is_help,
        rich_markup_mode=None,
        pretty_exceptions_enable=False,
        add_completion=False,
    )


app = _make_app(
    "AI-first Anime365 (Smotret-Anime) + AniList CLI, 2-way sync daemon, and subtitle toolkit."
)
subs_app = _make_app(
    "Public subtitle fetch, episode audit/diff, SQLite FTS5 indexing, quotes, and difficulty."
)
plan_app = _make_app("Backlog watchability, ongoing release radar, and franchise sequel audit.")
prefs_app = _make_app(
    "Manage global and per-show studio, quality, and resolution preferences.",
    no_args_is_help=False,
)
anki_app = _make_app("Mine sentence cards into Anki via AnkiConnect.")
index_app = _make_app("Manage local Anime365 catalog index and Fribb ID mapping.")
auth_app = _make_app("Manage AniList and Anime365 Keychain credentials.")
skill_app = _make_app(
    "Manage bundled Agent Skill (SKILL.md) for Antigravity, Claude, and Codex.",
    no_args_is_help=False,
)

app.add_typer(subs_app, name="subs")
app.add_typer(plan_app, name="plan")
app.add_typer(prefs_app, name="prefs")
app.add_typer(anki_app, name="anki")
app.add_typer(index_app, name="index")
app.add_typer(auth_app, name="auth")
app.add_typer(skill_app, name="skill")

# Common option type aliases (kept lightweight at import time)
TextOpt = Annotated[bool, typer.Option("--text", help="Render concise human-readable text.")]
PrettyOpt = Annotated[bool, typer.Option("--pretty", help="Pretty-print indented JSON.")]
SkillTargetType = Literal["agents", "claude", "codex", "all"]
QualityType = Literal["bd", "tv", "dvd"]
SyncPolicyType = Literal["higher_progress", "anilist_wins", "anime365_wins", "manual"]
SyncDirectionType = Literal["both", "anilist_to_a365", "a365_to_anilist"]
SubLangType = Literal["subJa", "subEn", "subRu", "subUk"]
ListStatusType = Literal["CURRENT", "PLANNING", "COMPLETED", "PAUSED", "DROPPED", "REPEATING"]


def _create_context() -> Any:
    """Lazy AppContext factory (monkeypatchable in tests)."""
    from anime365_cli.runtime import AppContext

    return AppContext()


def _run_service(
    fn: Callable[[Any], Coroutine[Any, Any, Any]],
    *,
    text: bool = False,
    pretty: bool = False,
    text_renderer: Callable[[Any], str] | None = None,
    emit_output: bool = True,
) -> Any:
    """Run an async Anime365Service call with deterministic lifecycle & error handling."""

    async def _inner() -> Any:
        ctx = _create_context()
        try:
            from anime365_cli.service import Anime365Service

            svc = Anime365Service(ctx)
            return await fn(svc)
        finally:
            await ctx.aclose()

    try:
        res = asyncio.run(_inner())
    except typer.Exit:
        raise
    except Exception as exc:
        emit_error(exc, text=text)

    if emit_output:
        emit(res, text=text, pretty=pretty, text_renderer=text_renderer)
    return res


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"anime365 {__version__}")
        raise typer.Exit()


@app.callback()
def _root_callback(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            "-V",
            callback=_version_callback,
            is_eager=True,
            help="Show anime365 CLI version and exit.",
        ),
    ] = False,
) -> None:
    _ = version


# ---------- Discovery & Show ----------


@app.command("search")
def cmd_search(
    query: Annotated[str | None, typer.Argument(help="Anime title query.")] = None,
    source: Annotated[
        Literal["both", "anilist", "anime365"],
        typer.Option("--source", help="Catalog source to query."),
    ] = "both",
    season: Annotated[
        Literal["WINTER", "SPRING", "SUMMER", "FALL", "AUTUMN"] | None,
        typer.Option("--season", help="Airing season filter."),
    ] = None,
    year: Annotated[int | None, typer.Option("--year", help="Season/release year.")] = None,
    media_status: Annotated[
        Literal["RELEASING", "FINISHED", "NOT_YET_RELEASED", "CANCELLED", "HIATUS"] | None,
        typer.Option("--status", help="Airing status filter."),
    ] = None,
    media_format: Annotated[
        Literal["TV", "TV_SHORT", "MOVIE", "SPECIAL", "OVA", "ONA", "MUSIC"] | None,
        typer.Option("--format", help="Anime format filter."),
    ] = None,
    genre: Annotated[
        list[str] | None, typer.Option("--genre", help="AniList genre (repeatable).")
    ] = None,
    tag: Annotated[
        list[str] | None, typer.Option("--tag", help="AniList tag (repeatable).")
    ] = None,
    min_score: Annotated[
        int | None, typer.Option("--min-score", help="Min AniList average score (0-100).")
    ] = None,
    page: Annotated[int, typer.Option("--page", min=1, help="Page number.")] = 1,
    limit: Annotated[int, typer.Option("--limit", min=1, max=50, help="Results per page.")] = 15,
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Search anime across AniList and Anime365 with resolved cross-platform IDs."""
    _run_service(
        lambda svc: svc.search_anime(
            query=query,
            source=source,
            season=season,
            year=year,
            media_status=media_status,
            media_format=media_format,
            genres=genre,
            tags=tag,
            min_score=min_score,
            page=page,
            limit=limit,
        ),
        text=text,
        pretty=pretty,
        text_renderer=render_search_text,
    )


@app.command("show")
def cmd_show(
    query: Annotated[str | None, typer.Argument(help="Anime title query.")] = None,
    al: Annotated[int | None, typer.Option("--al", help="AniList media ID.")] = None,
    a365: Annotated[int | None, typer.Option("--a365", help="Anime365 series ID.")] = None,
    mal: Annotated[int | None, typer.Option("--mal", help="MyAnimeList ID.")] = None,
    ep: Annotated[
        int | None,
        typer.Option("--ep", help="Episode number (returns grouped episode releases)."),
    ] = None,
    coverage: Annotated[
        bool,
        typer.Option(
            "--coverage",
            help="Show per-author episode coverage, ranges, qualities, and sample tids.",
        ),
    ] = False,
    full_scan: Annotated[
        bool,
        typer.Option(
            "--full-scan",
            help="Scan every episode for --coverage (even >120 ep shows; bypasses sampling).",
        ),
    ] = False,
    tr_type: Annotated[
        str | None,
        typer.Option(
            "--type", help="Filter episode releases/coverage by type (subRu/voiceRu/raw)."
        ),
    ] = None,
    quality: Annotated[
        QualityType | None,
        typer.Option("--quality", help="Filter episode releases/coverage by quality (bd/tv/dvd)."),
    ] = None,
    author: Annotated[
        str | None,
        typer.Option("--author", help="Filter episode releases/coverage by studio substring."),
    ] = None,
    spoilers: Annotated[
        bool, typer.Option("--spoilers", help="Include spoiler tags on anime profile.")
    ] = False,
    matrix: Annotated[
        bool,
        typer.Option("--matrix/--no-matrix", help="Include Anime365 release coverage summary."),
    ] = True,
    aniskip: Annotated[
        bool,
        typer.Option("--aniskip/--no-aniskip", help="Include AniSkip OP/ED timestamps for --ep."),
    ] = True,
    full: Annotated[
        bool,
        typer.Option("--full", help="Return full (non-compact) translation records for --ep."),
    ] = False,
    max_per_type: Annotated[
        int | None,
        typer.Option("--max-per-type", min=1, help="Cap translations per type group for --ep."),
    ] = None,
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Get full anime profile, grouped episode releases (--ep), or author coverage (--coverage)."""
    if not any(v is not None for v in (query, al, a365, mal)):
        emit_error(ValueError("Provide a title query or one of --al, --a365, --mal."), text=text)
    if full_scan and ep is not None:
        emit_error(
            ValueError("Specify either --ep or --coverage/--full-scan, not both."), text=text
        )
    if ep is not None and coverage:
        emit_error(ValueError("Specify either --ep or --coverage, not both."), text=text)
    if full_scan:
        coverage = True

    if coverage:
        _run_service(
            lambda svc: svc.get_series_coverage(
                anilist_id=al,
                series_id=a365,
                mal_id=mal,
                query=query,
                translation_type=tr_type,
                quality_type=quality,
                author_pattern=author,
                full_scan=full_scan,
            ),
            text=text,
            pretty=pretty,
            text_renderer=render_show_text,
        )
        return

    if ep is not None:
        _run_service(
            lambda svc: svc.get_episode_releases(
                episode_number=ep,
                anilist_id=al,
                series_id=a365,
                mal_id=mal,
                query=query,
                translation_type=tr_type,
                quality_type=quality,
                author_pattern=author,
                include_aniskip=aniskip,
                compact=not full,
                max_per_type=max_per_type,
            ),
            text=text,
            pretty=pretty,
            text_renderer=render_show_text,
        )
        return

    _run_service(
        lambda svc: svc.get_anime(
            anilist_id=al,
            series_id=a365,
            mal_id=mal,
            query=query,
            include_spoilers=spoilers,
            include_release_matrix=matrix,
        ),
        text=text,
        pretty=pretty,
        text_renderer=render_show_text,
    )


@app.command("moment")
def cmd_moment(
    moment: Annotated[
        str,
        typer.Argument(
            help="Anime365 moment ID or URL (e.g. https://smotret-anime.org/moments/248824)."
        ),
    ],
    streams: Annotated[
        Literal["none", "summary", "all"],
        typer.Option(
            "--streams",
            help="Stream output: 'summary' heights only (default), 'none', or 'all' (signed URLs).",
        ),
    ] = "summary",
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Resolve an Anime365 /moments/<id> URL into series, episode, and stream metadata."""
    _run_service(
        lambda svc: svc.get_moment(moment, include_streams=streams),
        text=text,
        pretty=pretty,
        text_renderer=render_moment_text,
    )


# ---------- Playback, Stream URL & Audio Clip ----------


@app.command("play")
def cmd_play(
    query: Annotated[str | None, typer.Argument(help="Anime title query.")] = None,
    ep: Annotated[
        int | None, typer.Option("--ep", help="Episode number to resolve/play (default: 1).")
    ] = None,
    al: Annotated[int | None, typer.Option("--al", help="AniList media ID.")] = None,
    a365: Annotated[int | None, typer.Option("--a365", help="Anime365 series ID.")] = None,
    mal: Annotated[int | None, typer.Option("--mal", help="MyAnimeList ID.")] = None,
    tid: Annotated[
        int | None, typer.Option("--tid", help="Explicit translation ID (works standalone too).")
    ] = None,
    tr_type: Annotated[
        str | None,
        typer.Option("--type", help="Preferred translation type (raw/subRu/voiceRu/subEn/subJa)."),
    ] = None,
    author: Annotated[
        str | None, typer.Option("--author", help="Preferred dub/fansub studio substring.")
    ] = None,
    quality: Annotated[
        QualityType | None, typer.Option("--quality", help="Preferred quality (bd/tv/dvd).")
    ] = None,
    min_height: Annotated[
        int | None,
        typer.Option(
            "--min-height",
            min=240,
            help="Minimum real embed height (e.g. 720); auto-falls back past fake-1080p embeds.",
        ),
    ] = None,
    sub2: Annotated[
        SubLangType | None,
        typer.Option("--sub2", help="Optional secondary softsub language for dual-sub playback."),
    ] = None,
    at: Annotated[
        str | None,
        typer.Option("--at", help="Start timestamp for IINA/mpv (MM:SS, H:MM:SS, or seconds)."),
    ] = None,
    pause: Annotated[
        bool,
        typer.Option("--pause", help="Start IINA/mpv paused (useful with --at)."),
    ] = False,
    player: Annotated[
        Literal["iina", "mpv", "browser", "none"],
        typer.Option("--player", help="Player to launch (or 'none' to resolve only)."),
    ] = "none",
    streams: Annotated[
        Literal["none", "summary", "best", "all"],
        typer.Option(
            "--streams",
            help="Stream info in JSON: none, summary (heights only, no URLs), best, or all.",
        ),
    ] = "none",
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Resolve best translation/subs/AniSkip and optionally launch IINA, mpv, or browser."""
    if not any(v is not None for v in (query, al, a365, mal, tid)):
        emit_error(
            ValueError("Provide a title query or one of --al, --a365, --mal, --tid."), text=text
        )

    ep_num = (
        ep
        if ep is not None
        else (
            None
            if tid is not None and not any(v is not None for v in (query, al, a365, mal))
            else 1
        )
    )
    _run_service(
        lambda svc: svc.resolve_stream_or_play(
            episode_number=ep_num,
            anilist_id=al,
            series_id=a365,
            mal_id=mal,
            query=query,
            translation_id=tid,
            translation_type=tr_type,
            author_pattern=author,
            quality_type=quality,
            min_height=min_height,
            secondary_sub_lang=sub2,
            start_time=at,
            paused=pause,
            launch_player=player,
            include_streams=streams,
        ),
        text=text,
        pretty=pretty,
        text_renderer=render_play_text,
    )


@app.command("stream-url")
def cmd_stream_url(
    query: Annotated[str | None, typer.Argument(help="Anime title query.")] = None,
    ep: Annotated[int | None, typer.Option("--ep", help="Episode number (default: 1).")] = None,
    al: Annotated[int | None, typer.Option("--al", help="AniList media ID.")] = None,
    a365: Annotated[int | None, typer.Option("--a365", help="Anime365 series ID.")] = None,
    mal: Annotated[int | None, typer.Option("--mal", help="MyAnimeList ID.")] = None,
    tid: Annotated[
        int | None, typer.Option("--tid", help="Explicit translation ID (works standalone too).")
    ] = None,
    tr_type: Annotated[
        str | None, typer.Option("--type", help="Translation type (default: raw).")
    ] = "raw",
    author: Annotated[str | None, typer.Option("--author", help="Studio substring.")] = None,
    quality: Annotated[
        QualityType | None, typer.Option("--quality", help="Source quality (bd/tv/dvd).")
    ] = None,
    lowest: Annotated[
        bool,
        typer.Option(
            "--lowest",
            help="Pick lowest resolution (e.g. 360p) for fast ffmpeg frame/audio probing.",
        ),
    ] = False,
    allow_multipart: Annotated[
        bool,
        typer.Option("--allow-multipart", help="Allow multipart streams (prints 1 URL per line)."),
    ] = False,
    as_json: Annotated[
        bool, typer.Option("--json", help="Emit JSON metadata instead of bare URL(s).")
    ] = False,
    pretty: PrettyOpt = False,
) -> None:
    """Print bare signed stream URL(s) for shell/ffmpeg pipelines without polluting LLM context."""
    if not any(v is not None for v in (query, al, a365, mal, tid)):
        emit_error(
            ValueError("Provide a title query or one of --al, --a365, --mal, --tid."), text=False
        )

    ep_num = (
        ep
        if ep is not None
        else (
            None
            if tid is not None and not any(v is not None for v in (query, al, a365, mal))
            else 1
        )
    )
    res = _run_service(
        lambda svc: svc.get_stream_url(
            episode_number=ep_num,
            anilist_id=al,
            series_id=a365,
            mal_id=mal,
            query=query,
            translation_id=tid,
            translation_type=tr_type,
            author_pattern=author,
            quality_type=quality,
            lowest=lowest,
            allow_multipart=allow_multipart,
        ),
        emit_output=False,
    )
    if as_json:
        emit(res, pretty=pretty)
    else:
        for url in res["urls"]:
            sys.stdout.write(f"{url}\n")


@app.command("clip")
def cmd_clip(
    query: Annotated[str | None, typer.Argument(help="Anime title query.")] = None,
    ep: Annotated[int | None, typer.Option("--ep", help="Episode number (default: 1).")] = None,
    at: Annotated[
        str, typer.Option("--at", help="Start timestamp (MM:SS, H:MM:SS, or seconds).")
    ] = "00:00",
    duration: Annotated[
        float, typer.Option("--duration", min=1.0, max=60.0, help="Clip duration in seconds.")
    ] = 12.0,
    al: Annotated[int | None, typer.Option("--al", help="AniList media ID.")] = None,
    a365: Annotated[int | None, typer.Option("--a365", help="Anime365 series ID.")] = None,
    mal: Annotated[int | None, typer.Option("--mal", help="MyAnimeList ID.")] = None,
    tid: Annotated[
        int | None, typer.Option("--tid", help="Explicit translation ID (works standalone too).")
    ] = None,
    tr_type: Annotated[
        str | None, typer.Option("--type", help="Audio track type (default: raw).")
    ] = "raw",
    author: Annotated[str | None, typer.Option("--author", help="Studio substring.")] = None,
    quality: Annotated[
        QualityType | None, typer.Option("--quality", help="Source quality (bd/tv/dvd).")
    ] = None,
    output: Annotated[
        str | None,
        typer.Option("-o", "--output", "--out", help="Optional destination .mp3 path."),
    ] = None,
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Cut a short MP3 audio clip directly via ffmpeg without exposing stream URLs."""
    if not any(v is not None for v in (query, al, a365, mal, tid)):
        emit_error(
            ValueError("Provide a title query or one of --al, --a365, --mal, --tid."), text=text
        )

    ep_num = (
        ep
        if ep is not None
        else (
            None
            if tid is not None and not any(v is not None for v in (query, al, a365, mal))
            else 1
        )
    )
    _run_service(
        lambda svc: svc.extract_audio_clip(
            episode_number=ep_num,
            start_time=at,
            duration_sec=duration,
            anilist_id=al,
            series_id=a365,
            mal_id=mal,
            query=query,
            translation_id=tid,
            translation_type=tr_type,
            author_pattern=author,
            quality_type=quality,
            output_path=output,
        ),
        text=text,
        pretty=pretty,
        text_renderer=render_media_capture_text,
    )


@app.command("frames")
def cmd_frames(
    query: Annotated[str | None, typer.Argument(help="Anime title query.")] = None,
    ep: Annotated[int | None, typer.Option("--ep", help="Episode number (default: 1).")] = None,
    at: Annotated[
        str, typer.Option("--at", help="Start timestamp (MM:SS, H:MM:SS, or seconds).")
    ] = "00:00",
    duration: Annotated[
        float,
        typer.Option(
            "--duration",
            min=0.0,
            max=180.0,
            help="Window duration in seconds for grid contact sheet (0 or --single = 1 still).",
        ),
    ] = 30.0,
    fps: Annotated[
        float,
        typer.Option("--fps", min=0.1, max=4.0, help="Frames/sec for contact sheet (capped <=36)."),
    ] = 1.0,
    single: Annotated[
        bool,
        typer.Option(
            "--single", help="Extract one high-res still frame at --at instead of a grid."
        ),
    ] = False,
    width: Annotated[
        int, typer.Option("--width", min=160, max=640, help="Tile width in pixels for grid mode.")
    ] = 320,
    max_frames: Annotated[
        int, typer.Option("--max-frames", min=1, max=36, help="Max tiles in contact sheet.")
    ] = 36,
    lowest: Annotated[
        bool | None,
        typer.Option(
            "--lowest/--hi-res",
            help="Stream resolution (default: --lowest for grid, --hi-res for --single).",
        ),
    ] = None,
    al: Annotated[int | None, typer.Option("--al", help="AniList media ID.")] = None,
    a365: Annotated[int | None, typer.Option("--a365", help="Anime365 series ID.")] = None,
    mal: Annotated[int | None, typer.Option("--mal", help="MyAnimeList ID.")] = None,
    tid: Annotated[
        int | None, typer.Option("--tid", help="Explicit translation ID (works standalone too).")
    ] = None,
    tr_type: Annotated[
        str | None, typer.Option("--type", help="Video track type (default: raw).")
    ] = "raw",
    author: Annotated[str | None, typer.Option("--author", help="Studio substring.")] = None,
    quality: Annotated[
        QualityType | None, typer.Option("--quality", help="Source quality (bd/tv/dvd).")
    ] = None,
    output: Annotated[
        str | None,
        typer.Option("-o", "--output", "--out", help="Optional destination .jpg/.png path."),
    ] = None,
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Extract a tiled JPEG storyboard contact sheet or 1 high-res still via ffmpeg (0 URLs)."""
    if not any(v is not None for v in (query, al, a365, mal, tid)):
        emit_error(
            ValueError("Provide a title query or one of --al, --a365, --mal, --tid."), text=text
        )

    ep_num = (
        ep
        if ep is not None
        else (
            None
            if tid is not None and not any(v is not None for v in (query, al, a365, mal))
            else 1
        )
    )
    _run_service(
        lambda svc: svc.extract_frames(
            episode_number=ep_num,
            start_time=at,
            duration_sec=duration,
            fps=fps,
            single=single,
            tile_width=width,
            max_frames=max_frames,
            lowest=lowest,
            anilist_id=al,
            series_id=a365,
            mal_id=mal,
            query=query,
            translation_id=tid,
            translation_type=tr_type,
            author_pattern=author,
            quality_type=quality,
            output_path=output,
        ),
        text=text,
        pretty=pretty,
        text_renderer=render_media_capture_text,
    )


# ---------- Lists, Sync & Update ----------


@app.command("lists")
def cmd_lists(
    source: Annotated[
        Literal["merged", "anilist", "anime365", "watch_next"],
        typer.Option("--source", help="Which list view to fetch."),
    ] = "merged",
    status: Annotated[
        ListStatusType | None, typer.Option("--status", help="Filter by AniList status.")
    ] = None,
    custom_list: Annotated[
        str | None, typer.Option("--custom-list", help="Filter by AniList custom list name.")
    ] = None,
    query: Annotated[
        str | None, typer.Option("--query", help="Case-insensitive title substring filter.")
    ] = None,
    diff: Annotated[
        bool, typer.Option("--diff", help="Return only out-of-sync entries (merged view).")
    ] = False,
    diff_kind: Annotated[
        Literal["both_diff", "only_anilist", "only_anime365", "split"] | None,
        typer.Option("--diff-kind", help="Filter merged view to one diff category."),
    ] = None,
    summary: Annotated[
        bool,
        typer.Option(
            "--summary", help="Group merged diffs by category with counts and compact rows."
        ),
    ] = False,
    compact: Annotated[
        bool,
        typer.Option(
            "--compact/--full",
            help="Compact 1-line strings for diff/summary views (default: --compact).",
        ),
    ] = True,
    stats: Annotated[
        bool, typer.Option("--stats", help="Show AniList personal watch statistics instead.")
    ] = False,
    anilist_user: Annotated[
        str | None, typer.Option("--anilist-user", help="Public AniList username override.")
    ] = None,
    offset: Annotated[int, typer.Option("--offset", min=0, help="Pagination offset.")] = 0,
    limit: Annotated[int, typer.Option("--limit", min=1, max=200, help="Page size.")] = 50,
    fetch_all: Annotated[
        bool,
        typer.Option("--all", help="Return all matching items without pagination cap."),
    ] = False,
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Inspect AniList, Anime365, watch-next, merged diff, or watch statistics."""
    if stats:
        _run_service(
            lambda svc: svc.get_watch_stats(anilist_username=anilist_user),
            text=text,
            pretty=pretty,
            text_renderer=render_watch_stats_text,
        )
        return

    _run_service(
        lambda svc: svc.get_my_lists(
            source=source,
            status_filter=status,
            custom_list=custom_list,
            query=query,
            only_out_of_sync=diff,
            diff_kind=diff_kind,
            summary_by_category=summary,
            compact=compact,
            anilist_username=anilist_user,
            offset=offset,
            limit=limit,
            fetch_all=fetch_all,
        ),
        text=text,
        pretty=pretty,
        text_renderer=render_lists_text,
    )


@app.command("sync")
def cmd_sync(
    apply: Annotated[
        bool,
        typer.Option(
            "--apply/--dry-run",
            help="Write changes to AniList/Anime365 (default: --dry-run preview).",
        ),
    ] = False,
    policy: Annotated[
        SyncPolicyType, typer.Option("--policy", help="Conflict resolution policy.")
    ] = "higher_progress",
    direction: Annotated[
        SyncDirectionType, typer.Option("--direction", help="Sync direction.")
    ] = "both",
    prune: Annotated[
        bool,
        typer.Option(
            "--prune",
            help="Delete target-only entries absent from source (requires one-way --direction).",
        ),
    ] = False,
    actions: Annotated[
        Literal["compact", "none", "full"],
        typer.Option("--actions", help="Action list verbosity in JSON output."),
    ] = "compact",
    refresh_index: Annotated[
        bool,
        typer.Option("--refresh-index", help="Refresh local catalog index + Fribb map first."),
    ] = False,
    sequential: Annotated[
        bool,
        typer.Option(
            "--sequential/--no-sequential",
            help=(
                "Step AniList progress jumps (x..y) so feed shows 'watched episode x - y' "
                "(default: --sequential)."
            ),
        ),
    ] = True,
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Run one-shot 3-way merge sync between AniList and Anime365 (dry-run by default)."""
    _run_service(
        lambda svc: svc.sync_lists(
            dry_run=not apply,
            conflict_policy=policy,
            direction=direction,
            prune=prune,
            include_actions=actions,
            refresh_index=refresh_index,
            sequential_progress=sequential,
        ),
        text=text,
        pretty=pretty,
        text_renderer=render_sync_text,
    )


def _parse_id_list(values: list[str] | None, flag: str) -> list[int]:
    if not values:
        return []
    out: list[int] = []
    for raw in values:
        for tok in raw.split(","):
            s = tok.strip()
            if not s:
                continue
            try:
                out.append(int(s))
            except ValueError as exc:
                raise ValueError(f"Invalid integer '{s}' for {flag}.") from exc
    return list(dict.fromkeys(out))


@app.command("update")
def cmd_update(
    query: Annotated[str | None, typer.Argument(help="Anime title query.")] = None,
    al: Annotated[
        list[str] | None,
        typer.Option("--al", help="AniList media ID (repeatable or comma-separated for batch)."),
    ] = None,
    a365: Annotated[
        list[str] | None,
        typer.Option(
            "--a365", help="Anime365 series ID (repeatable or comma-separated for batch)."
        ),
    ] = None,
    mal: Annotated[
        list[str] | None,
        typer.Option("--mal", help="MyAnimeList ID (repeatable or comma-separated for batch)."),
    ] = None,
    status: Annotated[
        ListStatusType | None, typer.Option("--status", help="New watchlist status.")
    ] = None,
    progress: Annotated[
        int | None, typer.Option("--progress", min=0, help="Episodes watched.")
    ] = None,
    score: Annotated[
        int | None, typer.Option("--score", min=0, max=100, help="Raw 0-100 score.")
    ] = None,
    notes: Annotated[
        str | None, typer.Option("--notes", help="Personal review/comment text.")
    ] = None,
    notes_file: Annotated[
        str | None,
        typer.Option("--notes-file", help="Read notes from file path, or '-' for stdin."),
    ] = None,
    repeat: Annotated[int | None, typer.Option("--repeat", min=0, help="Rewatch count.")] = None,
    priority: Annotated[int | None, typer.Option("--priority", help="AniList priority.")] = None,
    custom_list: Annotated[
        list[str] | None, typer.Option("--custom-list", help="AniList custom list (repeatable).")
    ] = None,
    delete: Annotated[
        bool, typer.Option("--delete", help="Delete entry from target list(s).")
    ] = False,
    target: Annotated[
        Literal["both", "anilist", "anime365"],
        typer.Option("--target", help="Which platform(s) to mutate."),
    ] = "both",
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Preview resolved IDs and payload without mutating.")
    ] = False,
    sequential: Annotated[
        bool,
        typer.Option(
            "--sequential/--no-sequential",
            help=(
                "Step AniList progress jumps (x..y) so feed shows 'watched episode x - y' "
                "(default: --sequential)."
            ),
        ),
    ] = True,
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Atomically update or delete one or many anime across AniList and Anime365."""
    try:
        al_ids = _parse_id_list(al, "--al")
        a365_ids = _parse_id_list(a365, "--a365")
        mal_ids = _parse_id_list(mal, "--mal")
    except ValueError as exc:
        emit_error(exc, text=text)

    if not any((query, al_ids, a365_ids, mal_ids)):
        emit_error(ValueError("Provide a title query or one of --al, --a365, --mal."), text=text)
    if notes is not None and notes_file is not None:
        emit_error(ValueError("Specify either --notes or --notes-file, not both."), text=text)

    resolved_notes = notes
    if notes_file is not None:
        if notes_file == "-":
            resolved_notes = sys.stdin.read()
        else:
            p = Path(notes_file).expanduser()
            if not p.is_file():
                emit_error(ValueError(f"Notes file not found: {p}"), text=text)
            resolved_notes = p.read_text(encoding="utf-8")

    is_batch = len(al_ids) > 1 or len(a365_ids) > 1 or len(mal_ids) > 1
    if is_batch:
        provided_groups = [
            (key, ids)
            for key, ids in (
                ("anilist_id", al_ids),
                ("series_id", a365_ids),
                ("mal_id", mal_ids),
            )
            if ids
        ]
        if query or len(provided_groups) != 1:
            emit_error(
                ValueError(
                    "Batch update accepts multiple IDs for one ID type (--al, --a365, or --mal)."
                ),
                text=text,
            )
        id_key, id_vals = provided_groups[0]
        batch_targets = [{id_key: val} for val in id_vals]
        _run_service(
            lambda svc: svc.batch_update_watch_progress(
                targets=batch_targets,
                status=status,
                progress=progress,
                score_raw=score,
                notes=resolved_notes,
                repeat=repeat,
                priority=priority,
                custom_lists=custom_list,
                delete=delete,
                target=target,
                dry_run=dry_run,
                sequential_progress=sequential,
            ),
            text=text,
            pretty=pretty,
            text_renderer=render_update_text,
        )
        return

    _run_service(
        lambda svc: svc.update_watch_progress(
            anilist_id=al_ids[0] if al_ids else None,
            series_id=a365_ids[0] if a365_ids else None,
            mal_id=mal_ids[0] if mal_ids else None,
            query=query,
            status=status,
            progress=progress,
            score_raw=score,
            notes=resolved_notes,
            repeat=repeat,
            priority=priority,
            custom_lists=custom_list,
            delete=delete,
            target=target,
            dry_run=dry_run,
            sequential_progress=sequential,
        ),
        text=text,
        pretty=pretty,
        text_renderer=render_update_text,
    )


# ---------- Subtitles & Quotes ----------


@subs_app.command("get")
def cmd_subs_get(
    query: Annotated[str | None, typer.Argument(help="Anime title query.")] = None,
    ep: Annotated[int | None, typer.Option("--ep", help="Episode number (default: 1).")] = None,
    al: Annotated[int | None, typer.Option("--al", help="AniList media ID.")] = None,
    a365: Annotated[int | None, typer.Option("--a365", help="Anime365 series ID.")] = None,
    mal: Annotated[int | None, typer.Option("--mal", help="MyAnimeList ID.")] = None,
    lang: Annotated[
        SubLangType, typer.Option("--lang", help="Primary subtitle language.")
    ] = "subJa",
    sub2: Annotated[
        SubLangType | None,
        typer.Option("--sub2", help="Secondary subtitle language for dual-sub alignment."),
    ] = None,
    tid: Annotated[
        int | None,
        typer.Option("--tid", help="Explicit subtitle translation ID (works standalone too)."),
    ] = None,
    author: Annotated[
        str | None, typer.Option("--author", help="Subtitle author/studio substring.")
    ] = None,
    at: Annotated[
        str | None, typer.Option("--at", help="Center window around MM:SS timestamp.")
    ] = None,
    around: Annotated[
        int | None, typer.Option("--around", min=0, help="Center window around line index.")
    ] = None,
    context: Annotated[
        int, typer.Option("--context", min=1, max=100, help="Context lines around --at/--around.")
    ] = 12,
    offset: Annotated[int, typer.Option("--offset", min=0, help="Start line offset.")] = 0,
    limit: Annotated[
        int, typer.Option("--limit", min=1, max=250, help="Max lines to return.")
    ] = 80,
    fetch_all: Annotated[
        bool, typer.Option("--all", help="Return all episode dialogue lines without 250-line cap.")
    ] = False,
    path_only: Annotated[
        bool,
        typer.Option(
            "--path-only",
            help="Ensure .ass/.vtt is cached and print bare local path (or JSON with --json).",
        ),
    ] = False,
    as_json: Annotated[
        bool, typer.Option("--json", help="Emit JSON metadata alongside --path-only.")
    ] = False,
    signs: Annotated[
        bool, typer.Option("--signs", help="Include ASS signs/typesetting lines.")
    ] = False,
    fmt: Annotated[
        Literal["compact", "json"],
        typer.Option("--format", help="Line format inside JSON payload."),
    ] = "compact",
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Fetch public .ass/.vtt episode dialogue (100% free, no Anime365 auth needed)."""
    if not any(v is not None for v in (query, al, a365, mal, tid)):
        emit_error(
            ValueError("Provide a title query or one of --al, --a365, --mal, --tid."), text=text
        )

    ep_num = (
        ep
        if ep is not None
        else (
            None
            if tid is not None and not any(v is not None for v in (query, al, a365, mal))
            else 1
        )
    )
    if path_only:
        res = _run_service(
            lambda svc: svc.get_episode_subtitles(
                episode_number=ep_num,
                anilist_id=al,
                series_id=a365,
                mal_id=mal,
                query=query,
                primary_lang=lang,
                translation_id=tid,
                author_pattern=author,
                path_only=True,
                include_signs=signs,
            ),
            emit_output=False,
        )
        if as_json or pretty:
            emit(res, pretty=pretty)
        else:
            sys.stdout.write(f"{res['raw_path']}\n")
        return

    _run_service(
        lambda svc: svc.get_episode_subtitles(
            episode_number=ep_num,
            anilist_id=al,
            series_id=a365,
            mal_id=mal,
            query=query,
            primary_lang=lang,
            secondary_lang=sub2,
            translation_id=tid,
            author_pattern=author,
            at_time=at,
            around_line=around,
            context_lines=context,
            offset=offset,
            limit=limit,
            fetch_all=fetch_all,
            include_signs=signs,
            output_format=fmt,
        ),
        text=text,
        pretty=pretty,
        text_renderer=render_subs_text,
    )


@subs_app.command("audit")
def cmd_subs_audit(
    query: Annotated[str | None, typer.Argument(help="Anime title query.")] = None,
    ep: Annotated[int | None, typer.Option("--ep", min=1, help="Episode number.")] = None,
    al: Annotated[int | None, typer.Option("--al", help="AniList media ID.")] = None,
    a365: Annotated[int | None, typer.Option("--a365", help="Anime365 series ID.")] = None,
    mal: Annotated[int | None, typer.Option("--mal", help="MyAnimeList ID.")] = None,
    lang: Annotated[
        SubLangType, typer.Option("--lang", help="Target subtitle language to audit.")
    ] = "subRu",
    ref_lang: Annotated[
        Literal["subEn", "subJa", "subRu", "subUk", "none"],
        typer.Option(
            "--ref-lang", help="Reference subtitle language for aligned samples, or 'none'."
        ),
    ] = "subEn",
    tids: Annotated[
        str | None,
        typer.Option("--tids", help="Comma-separated translation IDs to compare directly."),
    ] = None,
    max_tracks: Annotated[
        int, typer.Option("--max-tracks", min=1, max=40, help="Max tracks to audit.")
    ] = 12,
    gap_sec: Annotated[
        int, typer.Option("--gap-sec", min=10, max=600, help="Flag dialogue gaps >= N seconds.")
    ] = 45,
    samples: Annotated[
        int,
        typer.Option(
            "--samples", min=0, max=20, help="Aligned dialogue sample points (0 disables)."
        ),
    ] = 6,
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Audit all subtitle tracks on an episode (gaps, signs, ads, dupes, aligned samples)."""
    parsed_tids: list[int] | None = None
    if tids is not None:
        try:
            parsed_tids = _parse_id_list([tids], "--tids")
        except ValueError as exc:
            emit_error(exc, text=text)
        if not parsed_tids or any(tid <= 0 for tid in parsed_tids):
            emit_error(
                ValueError("--tids must contain one or more positive integer IDs."),
                text=text,
            )
    if not parsed_tids and not any(v is not None for v in (query, al, a365, mal)):
        emit_error(
            ValueError("Specify an anime (`query`/`--a365`/`--al`/`--mal`) or `--tids`."),
            text=text,
        )
    ep_num = ep if ep is not None else (None if parsed_tids else 1)
    resolved_ref: Literal["subEn", "subJa", "subRu", "subUk"] | None = (
        None if ref_lang == "none" else ref_lang
    )
    _run_service(
        lambda svc: svc.audit_episode_subtitles(
            episode_number=ep_num,
            anilist_id=al,
            series_id=a365,
            mal_id=mal,
            query=query,
            lang=lang,
            ref_lang=resolved_ref,
            translation_ids=parsed_tids,
            max_tracks=max_tracks,
            gap_sec=gap_sec,
            samples=samples,
        ),
        text=text,
        pretty=pretty,
        text_renderer=render_subs_audit_text,
    )


@subs_app.command("index")
def cmd_subs_index(
    query: Annotated[str | None, typer.Argument(help="Anime title query.")] = None,
    lang: Annotated[
        SubLangType, typer.Option("--lang", help="Subtitle language to index.")
    ] = "subRu",
    al: Annotated[int | None, typer.Option("--al", help="AniList media ID.")] = None,
    a365: Annotated[int | None, typer.Option("--a365", help="Anime365 series ID.")] = None,
    from_list: Annotated[
        Literal["COMPLETED", "CURRENT", "PLANNING"] | None,
        typer.Option("--from-list", help="Batch-index shows from an AniList list status."),
    ] = None,
    anilist_user: Annotated[
        str | None, typer.Option("--anilist-user", help="Public AniList username override.")
    ] = None,
    ep_start: Annotated[int, typer.Option("--ep-start", min=1, help="First episode to index.")] = 1,
    episodes: Annotated[
        int, typer.Option("--episodes", min=1, max=100, help="Episodes per series to index.")
    ] = 3,
    author: Annotated[
        str | None, typer.Option("--author", help="Filter subtitle author substring.")
    ] = None,
    all_translations: Annotated[
        bool,
        typer.Option(
            "--all-translations",
            help="Index up to 5 tracks per episode (single show only; catches alt translations).",
        ),
    ] = False,
    max_series: Annotated[
        int, typer.Option("--max-series", min=1, max=100, help="Max series for --from-list.")
    ] = 15,
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Download and index public subtitles into local SQLite FTS5 for instant quote search."""
    _run_service(
        lambda svc: svc.index_subtitles(
            lang=lang,
            anilist_id=al,
            series_id=a365,
            query=query,
            from_list_status=from_list,
            anilist_username=anilist_user,
            episode_start=ep_start,
            episodes_per_series=episodes,
            author_pattern=author,
            all_translations=all_translations,
            max_series=max_series,
        ),
        text=text,
        pretty=pretty,
        text_renderer=render_subs_index_text,
    )


def _offline_db_path() -> Path:
    env_dir = os.environ.get("ANIME365_DATA_DIR")
    if env_dir:
        return Path(env_dir).expanduser() / "state.db"
    from platformdirs import user_data_dir

    return Path(user_data_dir("anime365")) / "state.db"


@subs_app.command("quotes")
def cmd_subs_quotes(
    query: Annotated[str, typer.Argument(help="FTS5 phrase or keyword query.")],
    lang: Annotated[
        SubLangType | None, typer.Option("--lang", help="Filter by subtitle lang.")
    ] = None,
    al: Annotated[int | None, typer.Option("--al", help="Filter by AniList media ID.")] = None,
    a365: Annotated[
        int | None, typer.Option("--a365", help="Filter by Anime365 series ID.")
    ] = None,
    completed: Annotated[
        bool,
        typer.Option("--completed", help="Restrict matches to your AniList COMPLETED shows."),
    ] = False,
    anilist_user: Annotated[
        str | None, typer.Option("--anilist-user", help="Public AniList username override.")
    ] = None,
    offset: Annotated[int, typer.Option("--offset", min=0, help="Pagination offset.")] = 0,
    limit: Annotated[int, typer.Option("--limit", min=1, max=200, help="Max matches.")] = 25,
    fmt: Annotated[
        Literal["compact", "json"],
        typer.Option("--format", help="Match format inside JSON payload."),
    ] = "compact",
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Instant offline SQLite FTS5 quote search across indexed subtitles."""
    if not completed:
        # Fast stdlib-only path: bypasses httpx/anime365/pydantic/keyring imports (~60 ms).
        from anime365_cli.db import search_quotes_sync

        try:
            res = search_quotes_sync(
                _offline_db_path(),
                query,
                lang=lang,
                series_ids=[a365] if a365 is not None else None,
                anilist_ids=[al] if al is not None else None,
                limit=limit,
                offset=offset,
            )
        except Exception as exc:
            emit_error(exc, text=text)
        if fmt == "compact":
            payload: dict[str, Any] = format_quotes_compact(res)
        else:
            for m in res["matches"]:
                m["timestamp"] = format_ms_compact(int(m["start_ms"]))
            payload = res
        emit(payload, text=text, pretty=pretty, text_renderer=render_quotes_text)
        return

    _run_service(
        lambda svc: svc.search_quotes(
            query=query,
            lang=lang,
            anilist_id=al,
            series_id=a365,
            only_completed=True,
            anilist_username=anilist_user,
            offset=offset,
            limit=limit,
            output_format=fmt,
        ),
        text=text,
        pretty=pretty,
        text_renderer=render_quotes_text,
    )


@subs_app.command("difficulty")
def cmd_subs_difficulty(
    query: Annotated[str | None, typer.Argument(help="Anime title query.")] = None,
    lang: Annotated[
        Literal["subJa", "subEn"], typer.Option("--lang", help="Target immersion language.")
    ] = "subJa",
    al: Annotated[int | None, typer.Option("--al", help="AniList media ID.")] = None,
    a365: Annotated[int | None, typer.Option("--a365", help="Anime365 series ID.")] = None,
    ep: Annotated[int, typer.Option("--ep", min=1, help="Episode to sample.")] = 1,
    rank_list: Annotated[
        Literal["PLANNING", "CURRENT", "PAUSED"] | None,
        typer.Option("--rank-list", help="Rank an entire AniList backlog status."),
    ] = None,
    anilist_user: Annotated[
        str | None, typer.Option("--anilist-user", help="Public AniList username override.")
    ] = None,
    anki: Annotated[
        bool, typer.Option("--anki/--no-anki", help="Compute Anki i+1 known-word coverage.")
    ] = True,
    anki_deck: Annotated[
        str | None, typer.Option("--anki-deck", help="Restrict Anki known words to one deck.")
    ] = None,
    anki_field: Annotated[
        list[str] | None, typer.Option("--anki-field", help="Anki vocabulary field (repeatable).")
    ] = None,
    max_series: Annotated[
        int, typer.Option("--max-series", min=1, max=50, help="Max series for --rank-list.")
    ] = 12,
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Measure subJa/subEn difficulty or rank AniList PLANNING shows for Anki i+1."""
    _run_service(
        lambda svc: svc.analyze_immersion_difficulty(
            lang=lang,
            anilist_id=al,
            series_id=a365,
            query=query,
            episode_number=ep,
            rank_list_status=rank_list,
            anilist_username=anilist_user,
            use_anki=anki,
            anki_deck=anki_deck,
            anki_fields=anki_field,
            max_series=max_series,
        ),
        text=text,
        pretty=pretty,
        text_renderer=render_difficulty_text,
    )


# ---------- Planners ----------


@plan_app.command("watchable")
def cmd_plan_watchable(
    status: Annotated[
        Literal["PLANNING", "CURRENT", "PAUSED", "ALL"],
        typer.Option("--status", help="AniList list status to inspect."),
    ] = "PLANNING",
    anilist_user: Annotated[
        str | None, typer.Option("--anilist-user", help="Public AniList username override.")
    ] = None,
    tr_type: Annotated[
        str | None, typer.Option("--type", help="Required translation type (voiceRu/subRu/subJa).")
    ] = None,
    author: Annotated[
        str | None, typer.Option("--author", help="Required dub/fansub studio substring.")
    ] = None,
    quality: Annotated[
        QualityType | None, typer.Option("--quality", help="Required quality (bd/tv/dvd).")
    ] = None,
    min_height: Annotated[
        int | None, typer.Option("--min-height", min=240, help="Min resolution height.")
    ] = None,
    binge: Annotated[
        bool, typer.Option("--binge", help="Require finished show with full episode coverage.")
    ] = False,
    genre: Annotated[
        list[str] | None, typer.Option("--genre", help="Required AniList genre (repeatable).")
    ] = None,
    tag: Annotated[
        list[str] | None, typer.Option("--tag", help="Required AniList tag (repeatable).")
    ] = None,
    media_format: Annotated[
        str | None, typer.Option("--format", help="Media format (TV/MOVIE/OVA/ONA).")
    ] = None,
    max_eps: Annotated[int | None, typer.Option("--max-eps", min=1, help="Max episodes.")] = None,
    min_score: Annotated[
        int | None, typer.Option("--min-score", min=0, max=100, help="Min AniList score.")
    ] = None,
    max_candidates: Annotated[
        int, typer.Option("--max-candidates", min=1, max=80, help="Max AniList entries to check.")
    ] = 35,
    limit: Annotated[int, typer.Option("--limit", min=1, max=50, help="Max matches.")] = 20,
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Cross-join AniList backlog with real Anime365 dub/fansub/BD availability."""
    _run_service(
        lambda svc: svc.find_watchable(
            list_status=status,
            anilist_username=anilist_user,
            translation_type=tr_type,
            author_pattern=author,
            quality_type=quality,
            min_height=min_height,
            binge_ready=binge,
            genres=genre,
            tags=tag,
            media_format=media_format,
            max_episodes=max_eps,
            min_score=min_score,
            max_candidates=max_candidates,
            limit=limit,
        ),
        text=text,
        pretty=pretty,
        text_renderer=render_plan_text,
    )


@plan_app.command("radar")
def cmd_plan_radar(
    anilist_user: Annotated[
        str | None, typer.Option("--anilist-user", help="Public AniList username override.")
    ] = None,
    bd: Annotated[
        bool, typer.Option("--bd/--no-bd", help="Check Blu-ray upgrades for PLANNING/PAUSED shows.")
    ] = True,
    feed_limit: Annotated[
        int, typer.Option("--feed-limit", min=10, max=300, help="Recent feed size.")
    ] = 120,
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Ongoing 3-stage release pipeline, studio lag ETAs, recent drops, and BD alerts."""
    _run_service(
        lambda svc: svc.release_radar(
            anilist_username=anilist_user,
            check_bd_upgrades=bd,
            recent_feed_limit=feed_limit,
        ),
        text=text,
        pretty=pretty,
        text_renderer=render_plan_text,
    )


@plan_app.command("audit")
def cmd_plan_audit(
    anilist_user: Annotated[
        str | None, typer.Option("--anilist-user", help="Public AniList username override.")
    ] = None,
    min_score: Annotated[
        int, typer.Option("--min-score", min=0, max=100, help="Min personal score on source show.")
    ] = 70,
    relation: Annotated[
        list[str] | None,
        typer.Option("--relation", help="Relation type (SEQUEL/SIDE_STORY/PREQUEL/SPIN_OFF)."),
    ] = None,
    availability: Annotated[
        bool,
        typer.Option("--availability/--no-availability", help="Check Anime365 release coverage."),
    ] = True,
    limit: Annotated[int, typer.Option("--limit", min=1, max=100, help="Max results.")] = 30,
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Find missing sequels, movies, and OVAs of shows you liked."""
    _run_service(
        lambda svc: svc.audit_franchise(
            anilist_username=anilist_user,
            min_score=min_score,
            relation_types=relation,
            check_availability=availability,
            limit=limit,
        ),
        text=text,
        pretty=pretty,
        text_renderer=render_plan_text,
    )


# ---------- Studio Preferences ----------


@prefs_app.callback(invoke_without_command=True)
def _prefs_default(
    ctx: typer.Context,
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    if ctx.invoked_subcommand is None:
        cmd_prefs_list(text=text, pretty=pretty)


@prefs_app.command("list")
def cmd_prefs_list(
    scope: Annotated[
        str | None,
        typer.Option(
            "--scope",
            help=(
                "Filter by scope: global, al:<id>, a365:<id> "
                "(includes :ep: overrides), or :ep:<spec>."
            ),
        ),
    ] = None,
    a365: Annotated[
        int | None,
        typer.Option("--a365", min=1, help="Filter preferences for one Anime365 series ID."),
    ] = None,
    al: Annotated[
        int | None,
        typer.Option("--al", min=1, help="Filter preferences for one AniList media ID."),
    ] = None,
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """List saved global and per-show studio/quality preferences (optionally filtered)."""
    _run_service(
        lambda svc: svc.manage_studio_preferences(
            action="list", scope=scope, series_id=a365, anilist_id=al
        ),
        text=text,
        pretty=pretty,
        text_renderer=render_prefs_text,
    )


@prefs_app.command("get")
def cmd_prefs_get(
    scope: Annotated[
        str,
        typer.Argument(
            help=(
                "Preference scope: global, al:<id>, a365:<id>, "
                "or :ep:<spec> (e.g. a365:8814:ep:8-10)."
            )
        ),
    ] = "global",
    episodes: Annotated[
        str | None,
        typer.Option(
            "--episodes",
            "--ep",
            help="Episode or range spec (e.g. '7', '8-10', '7,11-12') for per-episode preference.",
        ),
    ] = None,
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Get studio/quality preference for one scope (or episode override)."""
    _run_service(
        lambda svc: svc.manage_studio_preferences(action="get", scope=scope, episodes=episodes),
        text=text,
        pretty=pretty,
        text_renderer=render_prefs_text,
    )


@prefs_app.command("set")
def cmd_prefs_set(
    scope: Annotated[
        str,
        typer.Argument(
            help=(
                "Preference scope: global, al:<id>, a365:<id>, "
                "or :ep:<spec> (e.g. a365:8814:ep:8-10)."
            )
        ),
    ] = "global",
    episodes: Annotated[
        str | None,
        typer.Option(
            "--episodes",
            "--ep",
            help="Episode or range spec (e.g. '7', '8-10', '7,11-12') for per-episode override.",
        ),
    ] = None,
    tr_type: Annotated[
        str | None, typer.Option("--type", help="Preferred translation type.")
    ] = None,
    author: Annotated[
        str | None, typer.Option("--author", help="Preferred dub/fansub studio substring.")
    ] = None,
    quality: Annotated[
        QualityType | None, typer.Option("--quality", help="Preferred quality (bd/tv/dvd).")
    ] = None,
    min_height: Annotated[
        int | None, typer.Option("--min-height", min=240, help="Min resolution height.")
    ] = None,
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Save preferred studio/quality/height for a scope (replaces row; omitted flags clear)."""
    _run_service(
        lambda svc: svc.manage_studio_preferences(
            action="set",
            scope=scope,
            episodes=episodes,
            translation_type=tr_type,
            author_pattern=author,
            quality_type=quality,
            min_height=min_height,
        ),
        text=text,
        pretty=pretty,
        text_renderer=render_prefs_text,
    )


@prefs_app.command("delete")
def cmd_prefs_delete(
    scope: Annotated[
        str,
        typer.Argument(
            help=(
                "Preference scope: global, al:<id>, a365:<id>, "
                "or :ep:<spec> (e.g. a365:8814:ep:8-10)."
            )
        ),
    ] = "global",
    episodes: Annotated[
        str | None,
        typer.Option(
            "--episodes",
            "--ep",
            help="Episode or range spec (e.g. '7', '8-10', '7,11-12') for per-episode override.",
        ),
    ] = None,
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Delete studio/quality preference for one scope (or episode override)."""
    _run_service(
        lambda svc: svc.manage_studio_preferences(action="delete", scope=scope, episodes=episodes),
        text=text,
        pretty=pretty,
        text_renderer=render_prefs_text,
    )


# ---------- Anki Mining & Index ----------


@anki_app.command("mine")
def cmd_anki_mine(
    tid: Annotated[int, typer.Option("--tid", help="Primary subtitle translation ID.")],
    line: Annotated[
        int | None, typer.Option("--line", min=0, help="0-based subtitle line index.")
    ] = None,
    at: Annotated[
        str | None, typer.Option("--at", help="Timestamp (MM:SS) to pick nearest line.")
    ] = None,
    sec_tid: Annotated[
        int | None,
        typer.Option("--sec-tid", help="Optional secondary translation ID for back translation."),
    ] = None,
    deck: Annotated[str, typer.Option("--deck", help="Target Anki deck name.")] = "Anime Mining",
    model: Annotated[str, typer.Option("--model", help="Anki note model name.")] = "Basic",
    front: Annotated[str, typer.Option("--front", help="Front field name.")] = "Front",
    back: Annotated[str, typer.Option("--back", help="Back field name.")] = "Back",
    tag: Annotated[
        list[str] | None, typer.Option("--tag", help="Extra Anki tag (repeatable).")
    ] = None,
    media: Annotated[
        bool, typer.Option("--media", help="Attach ffmpeg audio clip & video frame.")
    ] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Preview card payload without calling AnkiConnect.")
    ] = False,
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Create a sentence-mining card in local Anki via AnkiConnect."""
    _run_service(
        lambda svc: svc.mine_anki_card(
            translation_id=tid,
            line_index=line,
            at_time=at,
            secondary_translation_id=sec_tid,
            deck_name=deck,
            model_name=model,
            front_field=front,
            back_field=back,
            tags=tag,
            include_media=media,
            dry_run=dry_run,
        ),
        text=text,
        pretty=pretty,
        text_renderer=render_anki_mine_text,
    )


@index_app.command("refresh")
def cmd_index_refresh(
    full: Annotated[
        bool, typer.Option("--full", help="Re-crawl entire Anime365 catalog from scratch.")
    ] = False,
    fribb: Annotated[
        bool, typer.Option("--fribb/--no-fribb", help="Also refresh Fribb/anime-lists ID map.")
    ] = True,
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Incrementally mirror Anime365 catalog IDs and Fribb/anime-lists into local SQLite."""
    _run_service(
        lambda svc: svc.refresh_catalog_index(force_full=full, include_fribb=fribb),
        text=text,
        pretty=pretty,
        text_renderer=render_index_refresh_text,
    )


# ---------- Status & Schema ----------


@app.command("status")
def cmd_status(
    audit: Annotated[
        bool, typer.Option("--audit", help="Include last 5 sync audit events.")
    ] = False,
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Show auth health, JWT expiry, active mirror, platformdirs paths, and SQLite cache stats."""
    _run_service(
        lambda svc: svc.status(include_audit=audit),
        text=text,
        pretty=pretty,
        text_renderer=render_status_text,
    )


def _describe_param(param: Any, ctx: Any) -> dict[str, Any]:
    td = getattr(param, "type_descriptor", None)
    ann = getattr(td, "annotation", None) if td is not None else None
    type_name = (
        param.display_type(ctx)
        if callable(getattr(param, "display_type", None))
        else str(ann or "text")
    )
    info: dict[str, Any] = {
        "name": param.name,
        "kind": getattr(param, "param_type_name", "option"),
        "opts": [*param.opts, *(getattr(param, "secondary_opts", None) or [])],
        "type": type_name,
        "required": bool(param.required),
        "multiple": bool(param.multiple),
    }
    if ann is not None and get_origin(ann) is Literal:
        info["choices"] = list(get_args(ann))
    if param.default is not None and not callable(param.default):
        info["default"] = str(param.default) if isinstance(param.default, Path) else param.default
    help_s = getattr(param, "help", None)
    if help_s:
        info["help"] = help_s
    return info


def _walk_command_tree(cmd: Any, path: list[str]) -> list[dict[str, Any]]:
    ctx = typer.Context(cmd)
    if hasattr(cmd, "list_commands"):
        out: list[dict[str, Any]] = []
        for name in cmd.list_commands(ctx):
            sub = cmd.get_command(ctx, name)
            if sub is not None:
                out.extend(_walk_command_tree(sub, [*path, name]))
        return out
    return [
        {
            "command": " ".join(path),
            "help": (cmd.help or "").strip(),
            "params": [_describe_param(p, ctx) for p in cmd.params if p.name != "help"],
        }
    ]


@app.command("schema")
def cmd_schema(
    command: Annotated[
        str | None,
        typer.Option("--command", help="Inspect one command or group (e.g. 'show', 'subs get')."),
    ] = None,
    pretty: PrettyOpt = False,
) -> None:
    """Emit machine-readable CLI command & parameter schema plus exit codes."""
    root = typer.main.get_command(app)
    commands = _walk_command_tree(root, [])
    if command:
        needle = " ".join(command.strip().split())
        matched = [
            c for c in commands if c["command"] == needle or c["command"].startswith(f"{needle} ")
        ]
        if not matched:
            sys.stderr.write(
                json.dumps(
                    {
                        "ok": False,
                        "error": {
                            "code": "not_found",
                            "message": f"Unknown command '{needle}'.",
                        },
                    },
                    separators=(",", ":"),
                )
                + "\n"
            )
            raise typer.Exit(code=EXIT_NOT_FOUND)
        commands = matched

    emit(
        {
            "cli": "anime365",
            "version": __version__,
            "exit_codes": EXIT_CODE_DOCS,
            "commands": commands,
        },
        pretty=pretty,
    )


# ---------- Bundled Agent Skill ----------


@skill_app.callback(invoke_without_command=True)
def _skill_default(
    ctx: typer.Context,
    target: Annotated[
        SkillTargetType, typer.Option("--target", help="Skill directory target.")
    ] = "agents",
    directory: Annotated[
        Path | None, typer.Option("--dir", help="Custom skill directory override.")
    ] = None,
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    if ctx.invoked_subcommand is None:
        cmd_skill_status(target=target, directory=directory, text=text, pretty=pretty)


@skill_app.command("status")
def cmd_skill_status(
    target: Annotated[
        SkillTargetType,
        typer.Option("--target", help="Target agent home (agents/claude/codex/all)."),
    ] = "agents",
    directory: Annotated[
        Path | None, typer.Option("--dir", help="Custom skill directory override.")
    ] = None,
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Check whether the bundled anime365 SKILL.md is installed and up to date."""
    from anime365_cli.skill_cmd import (
        get_bundled_skill_text,
        inspect_skill_status,
        resolve_target_dirs,
    )

    bundled = get_bundled_skill_text()
    rows = [
        inspect_skill_status(label, path, bundled_text=bundled)
        for label, path in resolve_target_dirs(target, custom_dir=directory)
    ]
    emit({"targets": rows}, text=text, pretty=pretty, text_renderer=render_skill_text)


@skill_app.command("install")
def cmd_skill_install(
    target: Annotated[
        SkillTargetType,
        typer.Option("--target", help="Target agent home (agents/claude/codex/all)."),
    ] = "agents",
    directory: Annotated[
        Path | None, typer.Option("--dir", help="Custom skill directory override.")
    ] = None,
    force: Annotated[
        bool, typer.Option("--force", help="Overwrite locally modified SKILL.md.")
    ] = False,
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Install the bundled anime365 Agent Skill into ~/.agents/skills/anime365 (or target)."""
    from anime365_cli.skill_cmd import install_skill

    try:
        rows = install_skill(target, custom_dir=directory, force=force)
    except ValueError as exc:
        emit_error(exc, text=text)
    emit({"results": rows}, text=text, pretty=pretty, text_renderer=render_skill_text)


@skill_app.command("uninstall")
def cmd_skill_uninstall(
    target: Annotated[
        SkillTargetType,
        typer.Option("--target", help="Target agent home (agents/claude/codex/all)."),
    ] = "agents",
    directory: Annotated[
        Path | None, typer.Option("--dir", help="Custom skill directory override.")
    ] = None,
    force: Annotated[
        bool, typer.Option("--force", help="Remove even if SKILL.md was modified locally.")
    ] = False,
    text: TextOpt = False,
    pretty: PrettyOpt = False,
) -> None:
    """Remove the installed anime365 Agent Skill."""
    from anime365_cli.skill_cmd import uninstall_skill

    try:
        rows = uninstall_skill(target, custom_dir=directory, force=force)
    except ValueError as exc:
        emit_error(exc, text=text)
    emit({"results": rows}, text=text, pretty=pretty, text_renderer=render_skill_text)


@skill_app.command("print")
def cmd_skill_print() -> None:
    """Print the bundled SKILL.md contents to stdout."""
    from anime365_cli.skill_cmd import get_bundled_skill_text

    sys.stdout.write(get_bundled_skill_text())


# ---------- Auth (Keychain & OAuth) ----------


def _capture_anilist_implicit_token(redirect_uri: str, client_id: str, timeout: int = 180) -> str:
    parsed = urlparse(redirect_uri)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 47365
    callback_path = parsed.path or "/callback"

    captured: dict[str, str] = {}
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            if self.path.split("?", 1)[0] == callback_path:
                body = OAUTH_CALLBACK_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/token":
                self.send_response(404)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
                tok = str(data.get("access_token") or "").strip()
            except Exception:
                tok = ""
            if not tok:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b"Missing access_token")
                return
            captured["token"] = tok
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"OK")
            done.set()

    server = HTTPServer((host, port), Handler)
    server.timeout = 1.0

    auth_url = "https://anilist.co/api/v2/oauth/authorize?" + urlencode(
        {"client_id": client_id, "response_type": "token"}
    )
    print(f"Opening AniList OAuth in your browser:\n  {auth_url}\n")
    print(f"Waiting for callback on {redirect_uri} (timeout {timeout}s)...")
    webbrowser.open(auth_url)

    def serve_loop() -> None:
        while not done.is_set():
            server.handle_request()

    thread = threading.Thread(target=serve_loop, daemon=True)
    thread.start()
    try:
        if not done.wait(timeout=timeout):
            raise TimeoutError("Timed out waiting for AniList OAuth callback.")
    finally:
        server.server_close()

    return captured["token"]


def _extract_pasted_token(raw: str) -> str:
    """Accept either a bare access_token or the full JSON copied from /api/accessToken."""
    text = raw.strip().strip('"').strip("'")
    if not text:
        return ""
    if text.startswith("{"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                data = obj.get("data")
                if isinstance(data, dict) and data.get("access_token"):
                    return str(data["access_token"]).strip()
                if obj.get("access_token"):
                    return str(obj["access_token"]).strip()
        except ValueError:
            pass
    return text


async def _auth_anilist_impl(
    *,
    client_id: str | None = None,
    token: str | None = None,
    username: str | None = None,
    oauth: bool = False,
    logout: bool = False,
    settings: Any | None = None,
) -> int:
    from anime365_cli.config import Settings, inspect_jwt_expiry
    from anime365_cli.runtime import AppContext

    cfg = settings or Settings()
    if logout:
        cfg.clear_anilist_token()
        print("Cleared AniList token from Keychain.")
        return 0
    if username:
        cfg.set_anilist_username(username)
        print(f"Saved public AniList username: {username}")
        if not token and not oauth:
            return 0

    tok = token
    if not tok:
        cid = client_id or cfg.anilist_client_id
        tok = _capture_anilist_implicit_token(cfg.anilist_redirect_uri, cid)

    ctx = AppContext(settings=cfg)
    try:
        ctx.anilist.set_token(tok)
        viewer = await ctx.anilist.get_viewer(force_refresh=True)
        backend = cfg.set_anilist_token(tok)
        cfg.set_anilist_username(str(viewer["name"]))
        jwt_info = inspect_jwt_expiry(tok)
        print(
            f"Connected AniList user `{viewer['name']}` (id={viewer['id']}); "
            f"token saved to {backend} (days remaining: {jwt_info.get('days_remaining')})."
        )
        return 0
    except Exception as exc:
        print(f"AniList authentication failed: {exc}", file=sys.stderr)
        return 1
    finally:
        await ctx.aclose()


async def _auth_anime365_impl(
    *,
    email: str | None = None,
    password: str | None = None,
    token: str | None = None,
    logout: bool = False,
    settings: Any | None = None,
) -> int:
    from anime365_cli.config import Settings
    from anime365_cli.runtime import AppContext

    cfg = settings or Settings()
    if logout:
        cfg.clear_anime365_token()
        print("Cleared Anime365 token from Keychain.")
        return 0

    ctx = AppContext(settings=cfg)
    try:
        tok = _extract_pasted_token(token) if token else ""
        user_email = email

        if not tok and not user_email:
            print(
                "Anime365 login method:\n"
                "  [1] Email & password (default)\n"
                "  [2] Browser /api/accessToken (for Google / VK / Shikimori accounts)"
            )
            choice = input("Choice [1/2]: ").strip() or "1"
            if choice == "1":
                user_email = input("Anime365 email: ").strip()
                if not user_email:
                    print("Email is required.", file=sys.stderr)
                    return 1
            elif choice == "2":
                url = f"{ctx.a365.active_api_url}/accessToken?app={cfg.anime365_app_id}"
                print(
                    "\nOpen this URL while logged in to Anime365 in your browser,\n"
                    "then paste either the `access_token` value or the whole JSON below:\n"
                    f"  {url}\n"
                )
                webbrowser.open(url)
                raw = getpass.getpass("Paste Anime365 access_token (or JSON): ")
                tok = _extract_pasted_token(raw)
            else:
                print(f"Invalid choice: {choice!r}. Expected 1 or 2.", file=sys.stderr)
                return 1

        if not tok and user_email:
            pwd = password or getpass.getpass("Anime365 password: ")
            if not pwd:
                print("Password is required.", file=sys.stderr)
                return 1
            tok = await ctx.a365.login(user_email, pwd)

        if not tok:
            print("No token provided.", file=sys.stderr)
            return 1

        ctx.a365.set_token(tok)
        me = await ctx.a365.get_me()
        backend = cfg.set_anime365_token(tok)
        print(
            f"Connected Anime365 user `{me.name}` (id={me.id}, isPremium={me.is_premium}); "
            f"token saved to {backend}."
        )
        return 0
    except Exception as exc:
        print(f"Anime365 authentication failed: {exc}", file=sys.stderr)
        return 1
    finally:
        await ctx.aclose()


@auth_app.command("status")
def cmd_auth_status(text: TextOpt = True, pretty: PrettyOpt = False) -> None:
    """Show auth health, JWT expiry, active mirror, and SQLite cache stats."""
    _run_service(
        lambda svc: svc.status(include_audit=False),
        text=text,
        pretty=pretty,
        text_renderer=render_status_text,
    )


@auth_app.command("anilist")
def cmd_auth_anilist(
    client_id: Annotated[
        str | None, typer.Option("--client-id", help="Override AniList OAuth client_id.")
    ] = None,
    token: Annotated[
        str | None, typer.Option("--token", help="Save an existing AniList JWT access token.")
    ] = None,
    username: Annotated[
        str | None, typer.Option("--username", help="Set public AniList username (no OAuth).")
    ] = None,
    oauth: Annotated[
        bool, typer.Option("--oauth", help="Force interactive browser OAuth flow.")
    ] = False,
    logout: Annotated[
        bool, typer.Option("--logout", help="Remove AniList token from Keychain.")
    ] = False,
) -> None:
    """Authenticate AniList via browser OAuth, direct token, or public username."""
    code = asyncio.run(
        _auth_anilist_impl(
            client_id=client_id,
            token=token,
            username=username,
            oauth=oauth,
            logout=logout,
        )
    )
    if code:
        raise typer.Exit(code=code)


@auth_app.command("anime365")
def cmd_auth_anime365(
    email: Annotated[
        str | None, typer.Option("--email", help="Login with Anime365 email & password.")
    ] = None,
    password: Annotated[
        str | None, typer.Option("--password", help="Optional password for non-interactive login.")
    ] = None,
    token: Annotated[
        str | None, typer.Option("--token", help="Save an existing access_token (or JSON).")
    ] = None,
    logout: Annotated[
        bool, typer.Option("--logout", help="Remove Anime365 token from Keychain.")
    ] = False,
) -> None:
    """Authenticate Anime365 via email/password or browser /api/accessToken."""
    code = asyncio.run(
        _auth_anime365_impl(
            email=email,
            password=password,
            token=token,
            logout=logout,
        )
    )
    if code:
        raise typer.Exit(code=code)


# ---------- Daemon & macOS launchd ----------


async def _daemon_loop(interval: int, policy: SyncPolicyType) -> int:
    ctx = _create_context()
    try:
        await ctx.ensure_ready()
        step = max(60, int(interval))
        print(
            f"anime365 sync daemon started (interval={step}s, policy={policy}).",
            flush=True,
        )
        cycle = 0
        while True:
            try:
                if cycle % 24 == 0:
                    await ctx.resolver.sync_catalog_index()
                    await ctx.resolver.refresh_fribb_map()
                res = await ctx.sync_engine.sync(
                    dry_run=False,
                    conflict_policy=policy,
                    direction="both",
                )
                print(
                    f"[sync {res['run_id']}] {json.dumps(res['summary'], ensure_ascii=False)}",
                    flush=True,
                )
            except Exception as exc:
                print(f"[sync error] {exc}", file=sys.stderr, flush=True)
            cycle += 1
            await asyncio.sleep(step)
    finally:
        await ctx.aclose()


@app.command("daemon")
def cmd_daemon(
    interval: Annotated[
        int, typer.Option("--interval", min=60, help="Sync poll interval in seconds.")
    ] = 600,
    policy: Annotated[
        SyncPolicyType, typer.Option("--policy", help="Conflict resolution policy.")
    ] = "higher_progress",
) -> None:
    """Run continuous headless 2-way sync loop."""
    try:
        asyncio.run(_daemon_loop(interval=interval, policy=policy))
    except KeyboardInterrupt:
        raise typer.Exit(code=0) from None


def _tail_lines(path: Path, *, limit: int = 5, chunk_bytes: int = 8192) -> list[str]:
    """Return up to the last `limit` non-empty lines from a log file by seeking from EOF."""
    if limit <= 0 or not path.is_file():
        return []
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            pos = fh.tell()
            buf = b""
            lines: list[str] = []
            while pos > 0 and len(lines) <= limit:
                read_size = min(chunk_bytes, pos)
                pos -= read_size
                fh.seek(pos)
                buf = fh.read(read_size) + buf
                lines = [ln for ln in buf.decode("utf-8", errors="replace").splitlines() if ln]
            return lines[-limit:]
    except OSError:
        return []


@app.command("launchd")
def cmd_launchd(
    action: Annotated[
        Literal["install", "uninstall", "status"],
        typer.Argument(help="LaunchAgent action: install, uninstall, or status."),
    ],
    interval: Annotated[
        int, typer.Option("--interval", min=60, help="Sync interval in seconds.")
    ] = 600,
    policy: Annotated[
        SyncPolicyType, typer.Option("--policy", help="Conflict resolution policy.")
    ] = "higher_progress",
) -> None:
    """Install, uninstall, or inspect the macOS LaunchAgent for background 2-way sync."""
    if sys.platform != "darwin":
        print("launchd management is only available on macOS.", file=sys.stderr)
        raise typer.Exit(code=EXIT_USAGE)

    if action == "status":
        from anime365_cli.config import Settings

        exists = LAUNCHD_PLIST_PATH.exists()
        print(f"Plist: {LAUNCHD_PLIST_PATH} ({'installed' if exists else 'not installed'})")
        res = subprocess.run(["launchctl", "list", LAUNCHD_LABEL], capture_output=True, text=True)
        print(res.stdout.strip() or res.stderr.strip())
        log_path = Settings().daemon_log_path
        recent = _tail_lines(log_path, limit=5)
        if recent:
            print(f"Recent log ({log_path}, last {len(recent)}):")
            for ln in recent:
                print(f"  {ln}")
        return

    if action == "uninstall":
        if LAUNCHD_PLIST_PATH.exists():
            subprocess.run(["launchctl", "unload", str(LAUNCHD_PLIST_PATH)], check=False)
            LAUNCHD_PLIST_PATH.unlink(missing_ok=True)
            print(f"Uninstalled {LAUNCHD_LABEL}.")
        else:
            print("Not installed.")
        return

    from anime365_cli.config import Settings

    exe = shutil.which("anime365") or str(Path(sys.executable).parent / "anime365")
    settings = Settings()
    settings.ensure_dirs()
    log_path = settings.daemon_log_path

    plist = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": [
            exe,
            "daemon",
            "--interval",
            str(max(60, int(interval))),
            "--policy",
            policy,
        ],
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(log_path),
        "StandardErrorPath": str(log_path),
    }
    LAUNCHD_PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    if LAUNCHD_PLIST_PATH.exists():
        subprocess.run(["launchctl", "unload", str(LAUNCHD_PLIST_PATH)], check=False)
    with LAUNCHD_PLIST_PATH.open("wb") as fh:
        plistlib.dump(plist, fh)
    subprocess.run(["launchctl", "load", str(LAUNCHD_PLIST_PATH)], check=True)
    print(f"Installed & started {LAUNCHD_LABEL} -> {LAUNCHD_PLIST_PATH}")
    print(f"Logs: {log_path}")


def main(argv: list[str] | None = None) -> None:
    app(args=argv)


if __name__ == "__main__":
    main()
