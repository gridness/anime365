# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""AI-first CLI output formatting: deterministic JSON stdout, structured stderr, semantic exits."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from typing import Any, NoReturn

import typer

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_NOT_FOUND = 3
EXIT_AUTH = 4
EXIT_RATE_LIMIT = 5

EXIT_CODE_DOCS: dict[int, str] = {
    EXIT_OK: "Success",
    EXIT_ERROR: "General or upstream API error",
    EXIT_USAGE: "Invalid arguments or validation error (do not retry)",
    EXIT_NOT_FOUND: "Anime, episode, translation, or subtitle not found (do not retry)",
    EXIT_AUTH: "Missing or rejected AniList/Anime365 credentials",
    EXIT_RATE_LIMIT: "Rate-limited or transient network failure (safe to retry with backoff)",
}


def format_ms_compact(ms: int) -> str:
    """Format milliseconds into MM:SS or H:MM:SS without importing pysubs2."""
    total_sec = max(0, int(ms) // 1000)
    hours, rem = divmod(total_sec, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def format_quotes_compact(res: dict[str, Any]) -> dict[str, Any]:
    """Deduplicate series/translation metadata and compact FTS5 quote matches."""
    series_map: dict[str, dict[str, Any]] = {}
    tr_map: dict[str, dict[str, Any]] = {}
    lines: list[str] = []
    for m in res["matches"]:
        sid_s = str(m["series_id"])
        if sid_s not in series_map:
            series_map[sid_s] = {
                "anilist_id": m.get("anilist_id"),
                "title": m.get("title_romaji") or m.get("title_en") or m.get("title_ru"),
            }
        tid_s = str(m["translation_id"])
        if tid_s not in tr_map:
            tr_map[tid_s] = {
                "series_id": m["series_id"],
                "ep": m.get("episode_int"),
                "lang": m.get("lang"),
                "q": m.get("quality_type"),
                "authors": m.get("authors"),
            }
        ts = format_ms_compact(int(m["start_ms"]))
        ep_lbl = (
            f"ep{m['episode_int']}" if m.get("episode_int") is not None else f"eid{m['episode_id']}"
        )
        lines.append(f"tr:{tid_s} {ep_lbl} {ts} [{m['line_index']}] {m['text']}")
    return {
        "total": res["total"],
        "offset": res["offset"],
        "limit": res["limit"],
        "has_more": res["has_more"],
        "series": series_map,
        "translations": tr_map,
        "matches": lines,
    }


def emit(
    data: Any,
    *,
    text: bool = False,
    pretty: bool = False,
    text_renderer: Callable[[Any], str] | None = None,
) -> None:
    """Write structured JSON (default) or compact human text to stdout."""
    if text:
        if text_renderer is not None:
            sys.stdout.write(text_renderer(data).rstrip("\n") + "\n")
        elif isinstance(data, str):
            sys.stdout.write(data.rstrip("\n") + "\n")
        else:
            sys.stdout.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        return

    if pretty:
        sys.stdout.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    else:
        sys.stdout.write(json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n")


def emit_error(exc: Exception, *, text: bool = False) -> NoReturn:
    """Emit structured JSON error to stderr and exit with semantic exit code."""
    from anime365_cli.service import classify_error

    err = classify_error(exc)
    if text:
        msg = f"error[{err.code}]: {err.message}"
        if err.hint:
            msg += f" ({err.hint})"
        sys.stderr.write(msg + "\n")
    else:
        sys.stderr.write(
            json.dumps(err.to_dict(), ensure_ascii=False, separators=(",", ":")) + "\n"
        )
    raise typer.Exit(code=err.exit_code)


def render_status_text(data: dict[str, Any]) -> str:
    al = data.get("anilist") or {}
    a3 = data.get("anime365") or {}
    paths = data.get("paths") or {}
    counts = (data.get("cache") or {}).get("counts") or {}
    lines = [
        f"anime365 {data.get('version')}",
        f"Data:  {paths.get('data_dir')}",
        f"Cache: {paths.get('cache_dir')}",
        f"Logs:  {paths.get('log_dir')}",
    ]
    al_v = al.get("viewer") or {}
    al_tok = al.get("token") or {}
    if al.get("authenticated"):
        lines.append(
            f"AniList: {al_v.get('name') or al.get('configured_username')} "
            f"(days_left={al_tok.get('days_remaining')})"
        )
    else:
        lines.append("AniList: not authenticated (`anime365 auth anilist`)")
    a3_u = a3.get("user") or {}
    if a3.get("authenticated"):
        lines.append(
            f"Anime365: {a3_u.get('name')} (premium={a3_u.get('is_premium')}, "
            f"mirror={a3.get('active_mirror')})"
        )
    else:
        lines.append("Anime365: not authenticated (`anime365 auth anime365`)")
    key_tables = {
        "series_index",
        "fribb_map",
        "sync_baseline",
        "subtitle_docs",
        "subtitle_lines",
    }
    lines.append("Cache: " + ", ".join(f"{k}={v}" for k, v in counts.items() if k in key_tables))
    return "\n".join(lines)


def render_search_text(data: dict[str, Any]) -> str:
    lines: list[str] = []
    al = data.get("anilist")
    if al:
        lines.append(f"[AniList: {al.get('count', 0)}]")
        for it in al.get("items") or []:
            ml = it.get("my_list")
            ml_s = f" [{ml['status']} {ml.get('progress') or 0}ep]" if ml else ""
            lines.append(
                f"  al:{it['anilist_id']} s:{it['series_id']} | {it.get('title_romaji')} "
                f"({it.get('format')} {it.get('year')}, {it.get('episodes')}ep){ml_s}"
            )
    a3 = data.get("anime365")
    if a3:
        lines.append(f"[Anime365: {a3.get('count', 0)}]")
        for it in a3.get("items") or []:
            lines.append(
                f"  s:{it['series_id']} al:{it['anilist_id']} | {it.get('title_romaji')} / "
                f"{it.get('title_ru')} ({it.get('type')} {it.get('year')}) {it.get('url')}"
            )
    return "\n".join(lines) or "No results."


def render_lists_text(data: dict[str, Any]) -> str:
    lines: list[str] = []
    summary = data.get("summary")
    if summary:
        lines.append(
            f"AniList={summary['anilist_total']} Anime365={summary['anime365_total']} "
            f"in_sync={summary['in_sync']} out_of_sync={summary['out_of_sync']} "
            f"(both_diff={summary['both_diff']}, only_al={summary['only_anilist']}, "
            f"only_a365={summary['only_anime365']}, split={summary['split']})"
        )
    cats = data.get("categories")
    if cats:
        for cat, block in cats.items():
            if not block["total"]:
                continue
            lines.append(f"\n== {cat} ({block['returned']}/{block['total']}) ==")
            lines.extend(f"  {row}" for row in block["items"])
        return "\n".join(lines)
    for it in data.get("items") or []:
        lines.append(it if isinstance(it, str) else json.dumps(it, ensure_ascii=False))
    return "\n".join(lines) or "Empty list."


def render_subs_text(data: dict[str, Any]) -> str:
    primary = data.get("primary") or {}
    win = data.get("window") or {}
    header = (
        f"s:{data.get('series_id')} ep{data.get('episode_number')} "
        f"tr:{primary.get('translation_id')} ({primary.get('lang')} {primary.get('quality_type')}) "
        f"[{win.get('start_line')}..{win.get('end_line')}/{win.get('total_lines')}]"
    )
    if "lines_text" in data:
        return f"{header}\n{data['lines_text']}"
    rows = [
        f"{row.get('timestamp')} [{row.get('line_index')}] {row.get('text')}"
        for row in (data.get("lines") or [])
    ]
    return "\n".join([header, *rows])


def render_subs_audit_text(data: dict[str, Any]) -> str:
    lines = [
        f"s:{data.get('series_id')} ep{data.get('episode_number')} ({data.get('lang')}) "
        f"tracks={data.get('tracks_audited')}/{data.get('tracks_total')}"
    ]
    ref = data.get("reference")
    if ref:
        lines.append(
            f"Ref: tr:{ref['translation_id']} {ref.get('lang')} {ref.get('quality_type')} "
            f"({ref.get('authors')}, {ref.get('dialogue_lines')} lines)"
        )
    for tr in data.get("tracks") or []:
        if tr.get("status") != "ok":
            lines.append(
                f"  tr:{tr['translation_id']} {tr.get('quality_type')}/{tr.get('height')}p "
                f"{tr.get('authors')} [UNAVAILABLE: {tr.get('error')}]"
            )
            continue
        dup = (
            f" dup={tr['duplicate_of']}({tr['similarity_pct']}%)" if tr.get("duplicate_of") else ""
        )
        gaps = f" gaps={len(tr.get('large_gaps') or [])}(max {tr.get('max_gap_s')}s)"
        ads = f" ads={tr.get('ad_hits')}" if tr.get("ad_hits") else ""
        lines.append(
            f"  tr:{tr['translation_id']} {tr.get('quality_type')}/{tr.get('height')}p "
            f"{tr.get('authors')} | dlg={tr.get('dialogue_lines')} signs={tr.get('sign_lines')} "
            f"styles={tr.get('styles_count')} end={tr.get('last_ts')}{gaps}{ads}{dup}"
        )
    samples = data.get("samples") or []
    if samples:
        lines.append("Samples:")
        for s in samples:
            ref_txt = f" [ref] {s['ref']}" if s.get("ref") else ""
            lines.append(f"  @ {s['ts']}{ref_txt}")
            for tid, txt in (s.get("tracks") or {}).items():
                lines.append(f"    tr:{tid}: {txt if txt is not None else '-'}")
    return "\n".join(lines)


def render_quotes_text(data: dict[str, Any]) -> str:
    lines = [f"Matches: {data.get('total', 0)}"]
    for m in data.get("matches") or []:
        if isinstance(m, str):
            lines.append(f"  {m}")
        else:
            lines.append(
                f"  tr:{m['translation_id']} ep{m.get('episode_int')} "
                f"{m.get('timestamp')} [{m['line_index']}] {m['text']}"
            )
    return "\n".join(lines)


def render_skill_text(data: dict[str, Any]) -> str:
    rows = data.get("targets") or data.get("results") or []
    lines = []
    for row in rows:
        if "state" in row:
            ver = row.get("installed_version") or "-"
            lines.append(
                f"{row['target']}: {row['state']} "
                f"(installed={ver}, bundled={row.get('bundled_version')}) -> {row['path']}"
            )
        elif "action" in row:
            lines.append(
                f"{row['target']}: {row['action']} (v{row.get('version')}) -> {row['path']}"
            )
        else:
            verb = "removed" if row.get("removed") else "not_installed"
            lines.append(f"{row['target']}: {verb} -> {row['path']}")
    return "\n".join(lines)
