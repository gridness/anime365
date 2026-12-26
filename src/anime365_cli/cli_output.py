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


def _fmt_pref_row(p: dict[str, Any]) -> str:
    parts = [str(p.get("scope_key") or "?")]
    if p.get("translation_type"):
        parts.append(f"type={p['translation_type']}")
    if p.get("author_pattern"):
        parts.append(f"author={p['author_pattern']}")
    if p.get("quality_type"):
        parts.append(f"q={p['quality_type']}")
    if p.get("min_height") is not None:
        parts.append(f"h>={p['min_height']}")
    return " | ".join(parts)


def render_prefs_text(data: dict[str, Any]) -> str:
    if "preferences" in data:
        rows = data.get("preferences") or []
        if not rows:
            return "No saved studio preferences."
        return "\n".join(_fmt_pref_row(r) for r in rows)
    if "saved" in data:
        return f"Saved: {_fmt_pref_row(data['saved'])}"
    if "deleted" in data:
        verb = "Deleted" if data.get("deleted") else "Not found"
        return f"{verb}: {data.get('scope')}"
    lines = [f"Scope: {data.get('scope')}"]
    pref = data.get("preference")
    lines.append(f"  exact: {_fmt_pref_row(pref) if pref else 'none'}")
    if data.get("resolved"):
        lines.append(f"  resolved: {_fmt_pref_row(data['resolved'])}")
    return "\n".join(lines)


def render_show_text(data: dict[str, Any]) -> str:
    # 1. Coverage mode (`show --coverage`)
    if "authors" in data and "total_episodes" in data:
        sampled = f" sampled={data.get('sampled_episodes_count')}" if data.get("sampled") else ""
        header = (
            f"s:{data.get('series_id')} {data.get('title') or ''} "
            f"({data.get('total_episodes')} eps{sampled}, authors={data.get('authors_count', 0)})"
        ).strip()
        lines = [header]
        for row in data.get("authors") or []:
            quals = ",".join(f"{k}:{v}" for k, v in (row.get("qualities") or {}).items())
            tids = ",".join(f"ep{k}={v}" for k, v in (row.get("sample_tids") or {}).items())
            lines.append(
                f"  {row.get('type')} | {row.get('authors')} | "
                f"{row.get('episodes_covered')}ep ({row.get('coverage_pct')}%) "
                f"[{row.get('ranges')}] {quals} {row.get('max_height')}p tids={tids}"
            )
        return "\n".join(lines)

    # 2. Episode releases mode (`show --ep N`)
    if "groups" in data:
        header = (
            f"s:{data.get('series_id')} ep{data.get('episode_number')} "
            f"({data.get('total_translations', 0)} tracks)"
        )
        if data.get("episode_title"):
            header += f" — {data['episode_title']}"
        lines = [header]
        for t_type, items in (data.get("groups") or {}).items():
            total_g = (data.get("group_totals") or {}).get(t_type, len(items))
            lines.append(f"  [{t_type}: {len(items)}/{total_g}]")
            for it in items:
                tid = it.get("id", it.get("translation_id"))
                q = it.get("q", it.get("quality_type"))
                h = it.get("h", it.get("height"))
                dur = it.get("dur", it.get("duration_s"))
                dur_s = f" {int(round(float(dur)))}s" if dur else ""
                auth = it.get("authors") or "-"
                url = f" {it['watch_url']}" if it.get("watch_url") else ""
                lines.append(f"    tr:{tid} {q}/{h}p{dur_s} {auth}{url}")
        skips = data.get("aniskip") or []
        if skips:
            skip_s = ", ".join(
                f"{s.get('skip_type')} {s.get('start_formatted')}-{s.get('end_formatted')}"
                for s in skips
            )
            lines.append(f"  aniskip: {skip_s}")
        return "\n".join(lines)

    # 3. Series profile mode (bare `show`)
    ids = data.get("ids") or {}
    al = data.get("anilist") or {}
    a3 = data.get("anime365") or {}
    al_titles = al.get("title") or {}
    a3_titles = a3.get("titles") or {}
    title = (
        al_titles.get("romaji")
        or a3_titles.get("romaji")
        or al_titles.get("english")
        or a3_titles.get("en")
        or a3_titles.get("ru")
        or "?"
    )
    fmt = al.get("format") or a3.get("type") or "?"
    year = al.get("year") or a3.get("year") or "?"
    eps = al.get("episodes") or a3.get("total_episodes") or "?"
    lines = [
        f"al:{ids.get('anilist_id')} mal:{ids.get('mal_id')} s:{ids.get('series_id')} | "
        f"{title} ({fmt} {year}, {eps}ep)"
    ]
    if al.get("my_list_entry"):
        mle = al["my_list_entry"]
        lines.append(
            f"  AniList: {mle.get('status')} progress={mle.get('progress')} "
            f"score={mle.get('score')}"
        )
    if a3.get("release_summary"):
        rs = a3["release_summary"]
        cov = ", ".join(f"{k}:{v}" for k, v in (rs.get("coverage_by_type") or {}).items())
        lines.append(f"  Releases: bd={rs.get('has_bd')} ({rs.get('bd_episodes_count')}) {cov}")
    if data.get("studio_preference"):
        lines.append(f"  Pref: {_fmt_pref_row(data['studio_preference'])}")
    for ep_pref in data.get("episode_preferences") or []:
        lines.append(f"  EpPref: {_fmt_pref_row(ep_pref)}")
    if a3.get("episodes"):
        ep_rows = a3["episodes"]
        lines.append(
            f"  Episodes: {a3.get('main_episodes_available', len(ep_rows))} main "
            f"(shown {len(ep_rows)})"
        )
        for ep_row in ep_rows:
            if ep_row.get("watch_urls"):
                urls = " ".join(f"{k}={v}" for k, v in ep_row["watch_urls"].items())
                lines.append(f"    ep{ep_row.get('episode_number')}: {urls}")
    if a3.get("url"):
        lines.append(f"  URL: {a3['url']}")
    return "\n".join(lines)


def render_play_text(data: dict[str, Any]) -> str:
    tr = data.get("translation") or {}
    pb = data.get("playback") or {}
    dur = tr.get("duration_s")
    dur_s = f" {int(round(float(dur)))}s" if dur else ""
    auth_s = f" {tr['authors']}" if tr.get("authors") else ""
    lines = [
        f"s:{data.get('series_id')} ep{data.get('episode_number')} "
        f"tr:{tr.get('translation_id')} {tr.get('type')} {tr.get('quality_type')}/"
        f"{tr.get('height')}p{dur_s}{auth_s}"
    ]
    if tr.get("watch_url"):
        lines.append(f"  watch: {tr['watch_url']}")
    pb_parts = [f"player={pb.get('player')}", f"launched={pb.get('launched')}"]
    if pb.get("start_time"):
        pb_parts.append(f"at={pb['start_time']}")
    if pb.get("paused"):
        pb_parts.append("paused=True")
    if pb.get("pref_scope"):
        pb_parts.append(f"pref={pb['pref_scope']}")
    if pb.get("pref_fallback"):
        pf = pb["pref_fallback"]
        if isinstance(pf, dict):
            dropped = ",".join(str(x) for x in (pf.get("dropped") or [])) or "none"
            pb_parts.append(f"pref_fallback=dropped:{dropped}")
        else:
            pb_parts.append(f"pref_fallback={pf}")
    if pb.get("fallback_from"):
        ff = pb["fallback_from"]
        pb_parts.append(f"height_fallback_from=tr:{ff.get('translation_id')}")
    if pb.get("error"):
        pb_parts.append(f"error={pb['error']}")
    lines.append("  " + " ".join(pb_parts))
    if pb.get("note"):
        lines.append(f"  note: {pb['note']}")
    st = data.get("stream")
    if isinstance(st, dict):
        heights = st.get("available_heights")
        if not heights and st.get("streams"):
            heights = sorted(
                {int(s["height"]) for s in st["streams"] if s.get("height")},
                reverse=True,
            )
        if heights:
            lines.append(f"  heights: {heights}")
    if data.get("stream_error"):
        lines.append(f"  stream_error: {data['stream_error']}")
    return "\n".join(lines)


def render_media_capture_text(data: dict[str, Any]) -> str:
    kind = data.get("mode") or "clip"
    extra = ""
    if data.get("grid"):
        g = data["grid"]
        extra = f" grid={g.get('cols')}x{g.get('rows')}({g.get('frames')}f)"
    elif data.get("duration_sec") is not None and "mode" not in data:
        extra = f" dur={data['duration_sec']}s"
    lines = [
        f"{kind} s:{data.get('series_id')} ep{data.get('episode_number')} "
        f"tr:{data.get('translation_id')} @{data.get('start_time')}{extra} -> "
        f"{data.get('path')} ({data.get('bytes')} B)"
    ]
    ts = data.get("timestamps")
    if ts:
        lines.append(f"  timestamps: {', '.join(str(t) for t in ts)}")
    return "\n".join(lines)


def render_sync_text(data: dict[str, Any]) -> str:
    mode = "DRY-RUN" if data.get("dry_run") else "APPLIED"
    s = data.get("summary") or {}
    actions_cnt = s.get("applied_or_planned", len(data.get("actions") or []))
    lines = [
        f"Sync [{mode}] run={data.get('run_id')} actions={actions_cnt} "
        f"unchanged={s.get('unchanged', 0)} conflicts={s.get('conflicts', 0)} "
        f"unmapped=(al:{s.get('unmapped_anilist', 0)},a365:{s.get('unmapped_anime365', 0)})"
    ]
    for act in (data.get("actions") or [])[:40]:
        lines.append(f"  {act if isinstance(act, str) else json.dumps(act, ensure_ascii=False)}")
    for conf in (data.get("conflicts") or [])[:20]:
        if isinstance(conf, str):
            lines.append(f"  [conflict] {conf}")
        else:
            lines.append(
                f"  [conflict] al:{conf.get('anilist_id')} s:{conf.get('series_id')} "
                f"{conf.get('title') or ''}".rstrip()
            )
    return "\n".join(lines)


def _fmt_resolved_ids(resolved: dict[str, Any] | None) -> str:
    r = resolved or {}
    parts: list[str] = []
    if r.get("anilist_id") is not None:
        parts.append(f"al:{r['anilist_id']}")
    if r.get("series_id") is not None:
        parts.append(f"s:{r['series_id']}")
    if not parts and r.get("mal_id") is not None:
        parts.append(f"mal:{r['mal_id']}")
    return " ".join(parts) or "unresolved"


def render_update_text(data: dict[str, Any]) -> str:
    mode = "DRY-RUN" if data.get("dry_run") else "APPLIED"
    if "results" in data:
        lines = [
            f"Batch update [{mode}] ok={data.get('succeeded', 0)}/{data.get('total', 0)} "
            f"failed={data.get('failed', 0)}"
        ]
        for r in data.get("results") or []:
            label = _fmt_resolved_ids(r.get("resolved") or r.get("input"))
            if r.get("ok"):
                st = "ok"
            elif r.get("error"):
                st = f"ERR: {r['error']}"
            elif r.get("errors"):
                err_s = "; ".join(f"{k}={v}" for k, v in r["errors"].items())
                st = f"ERR: {err_s}"
            else:
                st = "ERR"
            lines.append(f"  {label} -> {st}")
        return "\n".join(lines)

    ids_s = _fmt_resolved_ids(data.get("resolved"))
    is_delete = bool(data.get("delete") or data.get("deleted"))
    parts = [f"Update [{mode}] {ids_s}"]
    if is_delete:
        parts.append("action=delete")
    planned = data.get("planned")
    if isinstance(planned, dict):
        al_p = planned.get("anilist") or {}
        a3_p = planned.get("anime365") or {}
        st_val = al_p.get("status") or a3_p.get("status")
        prog_val = (
            al_p.get("progress") if al_p.get("progress") is not None else a3_p.get("episodes")
        )
        if st_val is not None:
            parts.append(f"status={st_val}")
        if prog_val is not None:
            parts.append(f"progress={prog_val}")
    else:
        al_r = data.get("anilist") or {}
        a3_r = data.get("anime365") or {}
        st_val = al_r.get("status") or a3_r.get("status")
        prog_val = (
            al_r.get("progress") if al_r.get("progress") is not None else a3_r.get("episodes")
        )
        if st_val is not None:
            parts.append(f"status={st_val}")
        if prog_val is not None:
            parts.append(f"progress={prog_val}")
    errs = data.get("errors")
    if isinstance(errs, dict) and errs:
        parts.append("errors=" + ",".join(f"{k}:{v}" for k, v in errs.items()))
    return " ".join(parts)


def render_watch_stats_text(data: dict[str, Any]) -> str:
    user = data.get("user") or {}
    st = data.get("anime_statistics") or {}
    return (
        f"AniList stats: {user.get('name')} | count={st.get('count')} "
        f"eps={st.get('episodes_watched')} hours={st.get('hours_watched')} "
        f"mean={st.get('mean_score')}"
    )


def render_plan_text(data: dict[str, Any]) -> str:
    if "matches" in data:
        lines = [
            f"Watchable: {data.get('matches_count', 0)} matches "
            f"(inspected {data.get('candidates_inspected', 0)}/"
            f"{data.get('after_anilist_filters', 0)})"
        ]
        for m in data.get("matches") or []:
            eps = m.get("episodes_total")
            eps_s = f" {eps}ep" if eps else ""
            lines.append(
                f"  al:{m.get('anilist_id')} s:{m.get('series_id')} | {m.get('title')} "
                f"({m.get('format') or '?'}{eps_s}, bd={m.get('has_bd')})"
            )
        return "\n".join(lines)
    if "ongoing_pipeline" in data:
        lines = [
            f"Radar: ongoing={len(data.get('ongoing_pipeline') or [])} "
            f"drops={len(data.get('recent_matching_drops') or [])} "
            f"bd_ready={len(data.get('bd_ready_in_backlog') or [])}"
        ]
        for row in (data.get("ongoing_pipeline") or [])[:20]:
            aired = row.get("jp_aired_episode")
            aired_s = str(aired) if aired is not None else "?"
            lines.append(
                f"  [ongoing] s:{row.get('series_id')} {row.get('title')} "
                f"ep={row.get('my_progress', 0)}/{aired_s}"
            )
        for row in (data.get("bd_ready_in_backlog") or [])[:15]:
            lines.append(f"  [bd] s:{row.get('series_id')} {row.get('title')}")
        return "\n".join(lines)
    if "missing_installments" in data:
        lines = [
            f"Franchise audit: {data.get('returned', 0)}/"
            f"{data.get('total_missing_found', 0)} missing"
        ]
        for m in data.get("missing_installments") or []:
            lines.append(
                f"  al:{m.get('anilist_id')} [{m.get('relation_type') or '?'}] {m.get('title')} "
                f"(from {m.get('from_watched_title') or '?'})"
            )
        return "\n".join(lines)
    return json.dumps(data, ensure_ascii=False)


def render_subs_index_text(data: dict[str, Any]) -> str:
    return (
        f"Indexed ({data.get('lang')}): series={data.get('series_targeted')} "
        f"eps={data.get('episodes_indexed')} tracks={data.get('translations_indexed')} "
        f"total_docs={data.get('total_fts_docs')} total_lines={data.get('total_fts_lines')}"
    )


def render_difficulty_text(data: dict[str, Any]) -> str:
    if "ranked" in data:
        lines = [
            f"Difficulty ({data.get('lang')}, anki={data.get('anki_connected')}): "
            f"{data.get('ranked_count', 0)} ranked"
        ]
        for r in data.get("ranked") or []:
            known_s = (
                f"known={r['known_coverage_pct']}% "
                if r.get("known_coverage_pct") is not None
                else ""
            )
            lines.append(
                f"  s:{r.get('series_id')} {r.get('title')} | "
                f"{known_s}cpm={r.get('chars_per_min')} uniq={r.get('unique_tokens')}"
            )
        missing = data.get("without_target_subs") or []
        if missing:
            lines.append(f"  without_target_subs: {len(missing)}")
        return "\n".join(lines)
    known_s = (
        f" known={data['known_coverage_pct']}%"
        if data.get("known_coverage_pct") is not None
        else ""
    )
    return (
        f"Difficulty ({data.get('lang')}): lines={data.get('line_count')} "
        f"uniq={data.get('unique_tokens')} cpm={data.get('chars_per_min')}{known_s}"
    )


def render_anki_mine_text(data: dict[str, Any]) -> str:
    prefix = "[DRY-RUN]" if data.get("dry_run") else f"note_id={data.get('note_id')}"
    return (
        f"Anki {prefix} deck={data.get('deck_name')} @{data.get('timestamp')} | "
        f"{data.get('sentence')}"
    )


def render_index_refresh_text(data: dict[str, Any]) -> str:
    cat = data.get("catalog") or {}
    fr = data.get("fribb") or {}
    cat_total = cat.get("total_indexed", cat.get("indexed", 0))
    cat_upserted = cat.get("rows_upserted", 0)
    if fr.get("skipped") and fr.get("total_rows") is None:
        fr_s = "skipped"
    elif fr.get("skipped"):
        fr_s = f"{fr['total_rows']} (cached)"
    else:
        fr_s = str(fr.get("total_rows", 0))
    return f"Index refreshed: catalog={cat_total} (+{cat_upserted} upserted) fribb={fr_s}"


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
