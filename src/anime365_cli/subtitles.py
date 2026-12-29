# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""Public ASS/VTT subtitle engine (pysubs2), FTS5 indexing, AniSkip, and AnkiConnect mining."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import importlib
import math
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any, Literal

import httpx
import pysubs2
from rapidfuzz import fuzz

from anime365_cli.anime365_client import (
    Anime365Client,
    Translation,
    author_exact_match,
    author_matches_text,
    parse_main_episode_int,
)
from anime365_cli.config import Settings
from anime365_cli.db import Store

ANISKIP_BASE = "https://api.aniskip.com/v2/skip-times"

SIGN_STYLE_RE = re.compile(
    r"(?:^|[\W_])(?:"
    r"sign|signs|op|ed|opening|ending|karaoke|romaji|title|titles|note|notes|"
    r"credit|credits|logo|lyric|lyrics|screen|insert|eyecatch|next|preview|staff|song|"
    r"надпис\w*|опенинг\w*|эндинг\w*|караоке|песн\w*|титр\w*|заголов\w*|"
    r"назван\w*|кредит\w*|лого\w*|превью|анонс\w*|вставк\w*|примечан\w*"
    r")(?:$|[\W_\d])",
    re.IGNORECASE,
)
CAMEL_SIGN_STYLE_RE = re.compile(
    r"(?:^|[\W_])(?:Signs?|Title|Titles|Credit|Credits|Lyrics?|Karaoke|Opening|Ending|"
    r"Logo|Song|Insert|Screen|Eyecatch)(?=[A-Z]|$|[\W_\d])"
    r"|(?<=[a-zа-яё])(?:Signs?|Title|Titles|Credit|Credits|Lyrics?|Karaoke|Opening|Ending|"
    r"Logo|Song|Insert|Screen|Eyecatch)(?:$|[\W_\d])"
)
POS_MOVE_RE = re.compile(r"\\(?:pos|move)\s*\(")
VECTOR_DRAW_RE = re.compile(r"\\p[1-9]\b")
WHITESPACE_RE = re.compile(r"\s+")
JA_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]+[\u3040-\u309f]*|[\u30a0-\u30ff]{2,}")
EN_TOKEN_RE = re.compile(r"[a-z]+(?:'[a-z]+)?")
HTML_TAG_RE = re.compile(r"<[^>]+>")
AD_URL_RE = re.compile(
    r"(?:https?://\S+|vk\.com/\S+|t\.me/\S+|discord\.gg/\S+)",
    re.IGNORECASE,
)
AD_TEXT_RE = re.compile(
    r"(?:подписыв\w*|телеграм\w*|группа\s+вк|наш\s+сайт|перевод\s+выполнен|спонсор\w*)",
    re.IGNORECASE,
)
NORM_ALNUM_RE = re.compile(r"[^\w]+", re.UNICODE)

EN_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "that",
        "have",
        "for",
        "not",
        "with",
        "you",
        "this",
        "but",
        "his",
        "from",
        "they",
        "say",
        "her",
        "she",
        "will",
        "one",
        "all",
        "would",
        "there",
        "their",
        "what",
        "out",
        "about",
        "who",
        "get",
        "which",
        "when",
        "make",
        "can",
        "like",
        "time",
        "just",
        "him",
        "know",
        "take",
        "into",
        "your",
        "some",
        "could",
        "them",
        "see",
        "other",
        "than",
        "then",
        "now",
        "only",
        "come",
        "its",
        "over",
        "also",
        "back",
        "use",
        "two",
        "how",
        "our",
        "well",
        "way",
        "even",
        "new",
        "want",
        "because",
        "any",
        "these",
        "give",
        "day",
        "most",
        "are",
        "was",
        "were",
        "been",
        "being",
        "has",
        "had",
        "did",
        "does",
        "doing",
        "i'm",
        "it's",
        "don't",
        "can't",
        "won't",
        "you're",
        "we're",
        "they're",
        "isn't",
        "aren't",
        "wasn't",
        "weren't",
        "didn't",
        "doesn't",
    }
)


def format_ms(ms: int, *, subsecond: bool | Literal["auto"] = False) -> str:
    clamped = max(0, int(ms))
    if subsecond:
        total_tenths = (clamped + 50) // 100
        total_sec, tenths = divmod(total_tenths, 10)
        h, rem = divmod(total_sec, 3600)
        m, s = divmod(rem, 60)
        frac = f".{tenths}" if (subsecond is True or tenths != 0) else ""
        if h:
            return f"{h:02d}:{m:02d}:{s:02d}{frac}"
        return f"{m:02d}:{s:02d}{frac}"
    total_sec = clamped // 1000
    h, rem = divmod(total_sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def parse_timestamp_to_ms(raw: str | int | float) -> int:
    """Parse '14:22', '01:14:22.5', seconds, or milliseconds into milliseconds."""
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val) or val < 0:
            raise ValueError(f"Timestamp must be non-negative: {raw!r}")
        return round(val if val > 10_000 else val * 1000)
    s = raw.strip()
    if ":" not in s:
        try:
            val = float(s)
        except ValueError as exc:
            raise ValueError(f"Invalid timestamp: {raw!r}") from exc
        if not math.isfinite(val) or val < 0:
            raise ValueError(f"Timestamp must be non-negative: {raw!r}")
        return round(val if val > 10_000 else val * 1000)
    try:
        parts = [float(p) for p in s.split(":")]
    except ValueError as exc:
        raise ValueError(f"Invalid timestamp: {raw!r}") from exc
    if any(not math.isfinite(p) or p < 0 for p in parts):
        raise ValueError(f"Timestamp must be non-negative: {raw!r}")
    if len(parts) == 2:
        return round((parts[0] * 60 + parts[1]) * 1000)
    if len(parts) == 3:
        return round((parts[0] * 3600 + parts[1] * 60 + parts[2]) * 1000)
    raise ValueError(f"Unrecognized timestamp format: {raw!r}")


def _load_ssa_file(raw_text: str, *, fmt: str | None = None) -> pysubs2.SSAFile:
    try:
        return pysubs2.SSAFile.from_string(raw_text)
    except Exception:
        if fmt:
            return pysubs2.SSAFile.from_string(raw_text, format_=fmt)
        raise


def _is_sign_style(style: str) -> bool:
    return bool(style and (SIGN_STYLE_RE.search(style) or CAMEL_SIGN_STYLE_RE.search(style)))


def _is_sign_event(style: str, raw_text: str) -> bool:
    return _is_sign_style(style) or bool(POS_MOVE_RE.search(raw_text))


def parse_and_clean_subtitles(
    raw_text: str,
    *,
    include_signs: bool = False,
    fmt: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Parse ASS/VTT/SRT with pysubs2, stripping vector drawings, signs, and animation spam."""
    subs = _load_ssa_file(raw_text, fmt=fmt)
    cleaned: list[dict[str, Any]] = []
    max_end = 0

    for ev in subs.events:
        if ev.is_comment:
            continue
        ev_text = ev.text or ""
        if VECTOR_DRAW_RE.search(ev_text):
            continue
        style = (ev.style or "").strip()
        if not include_signs and _is_sign_event(style, ev_text):
            continue
        plain = WHITESPACE_RE.sub(" ", ev.plaintext.replace("\\N", " ").replace("\\n", " ")).strip()
        if not plain:
            continue
        start_ms = int(ev.start)
        end_ms = int(ev.end)
        max_end = max(max_end, end_ms)

        # Deduplicate animated typesetting frames emitting identical adjacent text.
        if cleaned and cleaned[-1]["text"] == plain and start_ms - cleaned[-1]["end_ms"] <= 500:
            cleaned[-1]["end_ms"] = max(cleaned[-1]["end_ms"], end_ms)
            continue

        cleaned.append(
            {
                "start_ms": start_ms,
                "end_ms": end_ms,
                "style": style or None,
                "text": plain,
            }
        )

    cleaned.sort(key=lambda item: (item["start_ms"], item["end_ms"]))
    return cleaned, max_end


def analyze_raw_subtitle_metrics(
    raw_text: str,
    *,
    fmt: str | None = None,
    gap_threshold_ms: int = 45_000,
) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    """Compute structural quality metrics (gaps, signs, styles, ads, fingerprint) in one pass."""
    subs = _load_ssa_file(raw_text, fmt=fmt)

    total_events = 0
    sign_lines_count = 0
    styles_used: set[str] = set()
    dialogue_lines: list[dict[str, Any]] = []
    dialogue_max_end = 0
    overall_max_end = 0
    ad_candidates: list[tuple[int, bool, str]] = []

    for ev in subs.events:
        if ev.is_comment:
            continue
        total_events += 1
        start_ms = int(ev.start)
        end_ms = int(ev.end)
        overall_max_end = max(overall_max_end, end_ms)
        style = (ev.style or "").strip()
        if style:
            styles_used.add(style)
        ev_text = ev.text or ""
        if VECTOR_DRAW_RE.search(ev_text):
            sign_lines_count += 1
            continue
        plain = WHITESPACE_RE.sub(" ", ev.plaintext.replace("\\N", " ").replace("\\n", " ")).strip()
        if not plain:
            continue
        is_sign = _is_sign_event(style, ev_text)
        ad_candidates.append((start_ms, is_sign, plain))
        if is_sign:
            sign_lines_count += 1
            continue

        dialogue_max_end = max(dialogue_max_end, end_ms)
        if (
            dialogue_lines
            and dialogue_lines[-1]["text"] == plain
            and start_ms - dialogue_lines[-1]["end_ms"] <= 500
        ):
            dialogue_lines[-1]["end_ms"] = max(dialogue_lines[-1]["end_ms"], end_ms)
            continue

        dialogue_lines.append(
            {
                "start_ms": start_ms,
                "end_ms": end_ms,
                "style": style or None,
                "text": plain,
            }
        )

    dialogue_lines.sort(key=lambda item: (item["start_ms"], item["end_ms"]))

    first_ms = int(dialogue_lines[0]["start_ms"]) if dialogue_lines else 0
    last_ms = dialogue_max_end if dialogue_lines else overall_max_end

    # Restrict non-URL keyword ad hits to sign/credit styles or episode edges (first/last 90s).
    ad_hits = 0
    ad_samples: list[str] = []
    for ev_start, is_sign, plain in ad_candidates:
        near_edge = ev_start <= 90_000 or (last_ms > 0 and ev_start >= max(0, last_ms - 90_000))
        if AD_URL_RE.search(plain) or ((is_sign or near_edge) and AD_TEXT_RE.search(plain)):
            ad_hits += 1
            snippet = plain[:120]
            if len(ad_samples) < 3 and snippet not in ad_samples:
                ad_samples.append(snippet)

    # Track running max end_ms so overlapping simultaneous lines do not trigger false gaps.
    large_gaps: list[dict[str, Any]] = []
    max_gap_ms = 0
    if dialogue_lines:
        running_max_end = int(dialogue_lines[0]["end_ms"])
        for row in dialogue_lines[1:]:
            cur_start = int(row["start_ms"])
            cur_end = int(row["end_ms"])
            gap = cur_start - running_max_end
            if gap > max_gap_ms:
                max_gap_ms = gap
            if gap >= gap_threshold_ms:
                large_gaps.append(
                    {
                        "start": format_ms(running_max_end),
                        "end": format_ms(cur_start),
                        "duration_s": round(gap / 1000.0, 1),
                    }
                )
            if cur_end > running_max_end:
                running_max_end = cur_end
    large_gaps.sort(key=lambda g: float(g["duration_s"]), reverse=True)

    joined_norm = " ".join(
        NORM_ALNUM_RE.sub(" ", str(row["text"]).lower()).strip() for row in dialogue_lines
    )
    joined_norm = WHITESPACE_RE.sub(" ", joined_norm).strip()

    metrics = {
        "dialogue_lines": len(dialogue_lines),
        "sign_lines": sign_lines_count,
        "total_events": total_events,
        "styles_count": len(styles_used),
        "first_ts": format_ms(first_ms) if dialogue_lines else None,
        "last_ts": format_ms(last_ms) if last_ms else None,
        "duration_s": round(last_ms / 1000.0, 1) if last_ms else 0.0,
        "max_gap_s": round(max_gap_ms / 1000.0, 1) if max_gap_ms else 0.0,
        "large_gaps": large_gaps[:8],
        "ad_hits": ad_hits,
        "ad_samples": ad_samples,
    }
    return metrics, dialogue_lines, joined_norm


def _detect_duplicate_tracks(
    results: list[tuple[dict[str, Any], list[dict[str, Any]], str]],
) -> tuple[list[dict[str, Any]], dict[int, list[dict[str, Any]]], dict[int, int]]:
    """Flag tracks with >=95% full-script similarity to an earlier higher-ranked track."""
    seen_norms: list[tuple[int, str]] = []
    track_rows: list[dict[str, Any]] = []
    track_lines_by_tid: dict[int, list[dict[str, Any]]] = {}
    duplicate_target_by_tid: dict[int, int] = {}

    for row, lines, norm_text in results:
        tid = int(row["translation_id"])
        if row["status"] == "ok" and norm_text:
            best_dup: tuple[int, float] | None = None
            for prev_tid, prev_norm in seen_norms:
                max_len = max(len(norm_text), len(prev_norm))
                min_len = min(len(norm_text), len(prev_norm))
                if max_len == 0 or (min_len / max_len) < 0.90:
                    continue
                sim = float(fuzz.ratio(norm_text, prev_norm, score_cutoff=95.0))
                if sim >= 95.0 and (best_dup is None or sim > best_dup[1]):
                    best_dup = (prev_tid, sim)
            if best_dup is not None:
                row["duplicate_of"] = best_dup[0]
                row["similarity_pct"] = round(best_dup[1], 1)
                if best_dup[1] >= 99.0:
                    duplicate_target_by_tid[tid] = best_dup[0]
            else:
                seen_norms.append((tid, norm_text))
            track_lines_by_tid[tid] = lines
        track_rows.append(row)
    return track_rows, track_lines_by_tid, duplicate_target_by_tid


def _estimate_track_offset_ms(
    anchor_lines: list[dict[str, Any]],
    track_lines: list[dict[str, Any]],
    *,
    max_shift_ms: int = 30_000,
    bin_ms: int = 500,
) -> int:
    """Estimate constant track-vs-anchor timing shift via binned speech-onset cross-correlation."""
    if len(anchor_lines) < 5 or len(track_lines) < 5 or anchor_lines is track_lines:
        return 0
    ref_starts = [int(r["start_ms"]) for r in anchor_lines]
    tr_starts = [int(t["start_ms"]) for t in track_lines]
    bins: Counter[int] = Counter()
    j_lo = 0
    n_tr = len(tr_starts)
    for r_ms in ref_starts:
        while j_lo < n_tr and tr_starts[j_lo] < r_ms - max_shift_ms:
            j_lo += 1
        j = j_lo
        while j < n_tr and tr_starts[j] <= r_ms + max_shift_ms:
            b = round((tr_starts[j] - r_ms) / bin_ms)
            bins[b] += 1
            j += 1
    if not bins:
        return 0

    def _score(b: int) -> int:
        return bins[b - 1] + bins[b] + bins[b + 1]

    zero_score = _score(0)
    best_b = max(bins.keys(), key=_score)
    best_score = _score(best_b)
    if abs(best_b * bin_ms) < 1500:
        return 0
    min_needed = min(len(ref_starts), len(tr_starts), 5)
    if best_score < max(min_needed, int(zero_score * 1.4), zero_score + 4):
        return 0

    center = best_b * bin_ms
    diffs: list[int] = []
    j_lo = 0
    for r_ms in ref_starts:
        target = r_ms + center
        while j_lo < n_tr and tr_starts[j_lo] < target - 1500:
            j_lo += 1
        j = j_lo
        best_d: int | None = None
        while j < n_tr and tr_starts[j] <= target + 1500:
            d = tr_starts[j] - r_ms
            if best_d is None or abs(d - center) < abs(best_d - center):
                best_d = d
            j += 1
        if best_d is not None:
            diffs.append(best_d)
    if not diffs:
        return 0
    diffs.sort()
    return diffs[len(diffs) // 2]


def _build_aligned_samples(
    track_rows: list[dict[str, Any]],
    track_lines_by_tid: dict[int, list[dict[str, Any]]],
    duplicate_target_by_tid: dict[int, int],
    *,
    ref_lines: list[dict[str, Any]],
    samples: int,
) -> list[dict[str, Any]]:
    """Extract evenly spaced offset-compensated dialogue samples across audited tracks."""
    anchor_source = ref_lines or max(track_lines_by_tid.values(), key=len, default=[])

    # Always compute per-track timing shift vs anchor so track metrics report offset_s.
    offsets_by_tid: dict[int, int] = {}
    for row in track_rows:
        if row["status"] != "ok":
            continue
        tid = int(row["translation_id"])
        lines = track_lines_by_tid.get(tid, [])
        off_ms = _estimate_track_offset_ms(anchor_source, lines) if anchor_source else 0
        offsets_by_tid[tid] = off_ms
        row["offset_s"] = round(off_ms / 1000.0, 1)

    if samples <= 0 or not anchor_source:
        return []

    n_src = len(anchor_source)
    lo = min(n_src - 1, max(0, int(n_src * 0.08)))
    hi = max(lo, min(n_src - 1, int(n_src * 0.92)))
    if samples == 1 or hi == lo:
        indices = [lo]
    else:
        step = (hi - lo) / float(samples - 1)
        indices = list(dict.fromkeys(round(lo + i * step) for i in range(samples)))

    def _line_at(lines: list[dict[str, Any]], target_ms: int) -> str | None:
        if not lines:
            return None
        overlapping = [r for r in lines if int(r["start_ms"]) <= target_ms <= int(r["end_ms"])]
        if overlapping:
            return str(overlapping[0]["text"])
        best = min(lines, key=lambda r: abs(int(r["start_ms"]) - target_ms))
        if abs(int(best["start_ms"]) - target_ms) <= 3000:
            return str(best["text"])
        return None

    aligned: list[dict[str, Any]] = []
    for idx in indices:
        anchor = anchor_source[idx]
        t_ms = int(anchor["start_ms"])
        per_track: dict[str, str | None] = {}
        for row in track_rows:
            if row["status"] != "ok":
                continue
            tid = int(row["translation_id"])
            if tid in duplicate_target_by_tid:
                per_track[str(tid)] = f"={duplicate_target_by_tid[tid]}"
            else:
                off_ms = offsets_by_tid.get(tid, 0)
                per_track[str(tid)] = _line_at(track_lines_by_tid.get(tid, []), t_ms + off_ms)
        sample_entry: dict[str, Any] = {"ts": format_ms(t_ms), "tracks": per_track}
        if ref_lines:
            sample_entry["ref"] = str(anchor["text"])
        aligned.append(sample_entry)
    return aligned


def tokenize_text(text: str, lang: str) -> list[str]:
    """Tokenize Japanese (optional fugashi, else pure-Python script runs) or English words."""
    if lang.lower().startswith("ja") or lang == "subJa":
        try:
            fugashi = importlib.import_module("fugashi")

            tagger = _get_fugashi_tagger(fugashi)
            tokens: list[str] = []
            for word in tagger(text):
                pos1 = getattr(word.feature, "pos1", "")
                if pos1 in {"補助記号", "記号", "空白"}:
                    continue
                lemma = getattr(word.feature, "lemma", None) or word.surface
                if lemma and len(lemma.strip()) > 0:
                    tokens.append(str(lemma).split("-")[0])
            return tokens
        except Exception:
            return JA_TOKEN_RE.findall(text)

    words = EN_TOKEN_RE.findall(text.lower())
    return [w for w in words if len(w) >= 3 and w not in EN_STOPWORDS]


_FUGASHI_TAGGER: Any = None


def _get_fugashi_tagger(fugashi_mod: Any) -> Any:
    global _FUGASHI_TAGGER
    if _FUGASHI_TAGGER is None:
        _FUGASHI_TAGGER = fugashi_mod.Tagger()
    return _FUGASHI_TAGGER


def pair_dual_lines(
    primary: list[dict[str, Any]],
    secondary: list[dict[str, Any]],
    *,
    tolerance_ms: int = 800,
) -> list[dict[str, Any]]:
    """Pair each primary subtitle line with overlapping secondary-language lines."""
    paired: list[dict[str, Any]] = []
    sec_idx = 0
    sec_len = len(secondary)

    for p in primary:
        p_start = int(p["start_ms"])
        p_end = int(p["end_ms"])
        while sec_idx < sec_len and int(secondary[sec_idx]["end_ms"]) < p_start - tolerance_ms:
            sec_idx += 1

        matches: list[str] = []
        j = sec_idx
        while j < sec_len and int(secondary[j]["start_ms"]) <= p_end + tolerance_ms:
            s_start = int(secondary[j]["start_ms"])
            s_end = int(secondary[j]["end_ms"])
            if s_end >= p_start - tolerance_ms and s_start <= p_end + tolerance_ms:
                matches.append(secondary[j]["text"])
            j += 1

        row = dict(p)
        row["timestamp"] = format_ms(p_start)
        row["secondary_text"] = " / ".join(dict.fromkeys(matches)) if matches else None
        paired.append(row)

    return paired


class SubtitleEngine:
    """Subtitle download, FTS5 indexing, dual-sub pairing, AniSkip, and Anki integration."""

    def __init__(
        self,
        settings: Settings,
        store: Store,
        a365: Anime365Client,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.a365 = a365
        self._http = http_client

    def rank_subtitle_translations(
        self,
        translations: list[Translation],
        *,
        lang_type: str,
        preferred_quality: str | None = None,
        author_pattern: str | None = None,
    ) -> list[Translation]:
        """Rank softsub translation candidates by author, qualityType, BD, and height."""
        candidates = [t for t in translations if t.is_active != 0 and t.type == lang_type]
        if not candidates:
            return []

        def score(t: Translation) -> tuple[int, int, int, int, int, int]:
            exact_author = (
                1
                if (
                    author_pattern
                    and author_exact_match(t.authors_summary, t.authors_list, author_pattern)
                )
                else 0
            )
            author_match = (
                1
                if (
                    author_pattern
                    and author_matches_text(t.authors_summary, t.authors_list, author_pattern)
                )
                else 0
            )
            qual_match = 1 if (preferred_quality and t.quality_type == preferred_quality) else 0
            is_bd = 1 if t.quality_type == "bd" else 0
            height = int(t.height or 0)
            prio = int(t.priority or 0)
            return (exact_author, author_match, qual_match, is_bd, height, prio)

        candidates.sort(key=score, reverse=True)
        return candidates

    def pick_subtitle_translation(
        self,
        translations: list[Translation],
        *,
        lang_type: str,
        preferred_quality: str | None = None,
        author_pattern: str | None = None,
    ) -> Translation | None:
        """Select the highest-ranked softsub translation matching criteria."""
        ranked = self.rank_subtitle_translations(
            translations,
            lang_type=lang_type,
            preferred_quality=preferred_quality,
            author_pattern=author_pattern,
        )
        return ranked[0] if ranked else None

    async def ensure_first_available(
        self,
        candidates: list[Translation],
        *,
        anilist_id: int | None = None,
        episode_int: int | None = None,
        include_signs: bool = False,
        force_refresh: bool = False,
        require_raw_file: bool = False,
    ) -> tuple[Translation, dict[str, Any], list[dict[str, Any]]] | None:
        """Try ranked subtitle candidates in order, skipping hardsub-only 404 tracks."""
        for tr in candidates:
            try:
                doc, lines = await self.ensure_indexed(
                    tr,
                    anilist_id=anilist_id,
                    episode_int=episode_int,
                    include_signs=include_signs,
                    force_refresh=force_refresh,
                    require_raw_file=require_raw_file,
                )
                if lines:
                    return tr, doc, lines
            except Exception:
                continue
        return None

    async def ensure_indexed(
        self,
        translation: Translation,
        *,
        anilist_id: int | None = None,
        episode_int: int | None = None,
        include_signs: bool = False,
        force_refresh: bool = False,
        require_raw_file: bool = False,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Download public .ass/.vtt if not cached, clean via pysubs2, and store in FTS5."""
        tid = int(translation.id)
        need_raw = require_raw_file or include_signs
        if not force_refresh:
            existing = await self.store.get_subtitle_doc(tid)
            if existing:
                raw_path_val = existing.get("raw_path")
                raw_file = Path(str(raw_path_val)) if raw_path_val else None
                raw_file_ok = bool(raw_file and raw_file.is_file())
                if not need_raw or raw_file_ok:
                    if include_signs and raw_file_ok and raw_file is not None:
                        raw_cached = raw_file.read_text(encoding="utf-8")
                        signed_lines, _ = parse_and_clean_subtitles(
                            raw_cached,
                            include_signs=True,
                            fmt=raw_file.suffix.lstrip(".") or None,
                        )
                        for idx, item in enumerate(signed_lines):
                            item["line_index"] = idx
                        return existing, signed_lines
                    lines = await self.store.get_all_subtitle_lines(tid)
                    return existing, lines

        raw_text: str | None = None
        ext = "ass"
        try:
            raw_text, _ = await self.a365.fetch_subtitle_text(tid, fmt="ass")
        except Exception:
            raw_text, _ = await self.a365.fetch_subtitle_text(tid, fmt="vtt")
            ext = "vtt"

        self.settings.ensure_dirs()
        raw_path = self.settings.subs_dir / f"{tid}.{ext}"
        raw_path.write_text(raw_text, encoding="utf-8")

        # Always index clean dialogue (include_signs=False) into SQLite/FTS5 so a first
        # fetch with --signs never pollutes quote search or later dialogue-only reads.
        dialogue_lines, duration_ms = parse_and_clean_subtitles(
            raw_text, include_signs=False, fmt=ext
        )
        doc = await self.store.upsert_subtitle_doc(
            translation_id=tid,
            series_id=int(translation.series_id or 0),
            anilist_id=anilist_id,
            episode_id=int(translation.episode_id or 0),
            episode_int=episode_int,
            lang=str(translation.type or "subUnknown"),
            quality_type=translation.quality_type,
            authors=translation.authors_summary,
            duration_ms=duration_ms,
            raw_path=str(raw_path),
            lines=dialogue_lines,
        )
        if include_signs:
            signed_lines, _ = parse_and_clean_subtitles(raw_text, include_signs=True, fmt=ext)
            for idx, item in enumerate(signed_lines):
                item["line_index"] = idx
            return doc, signed_lines
        indexed_lines = await self.store.get_all_subtitle_lines(tid)
        return doc, indexed_lines

    async def get_episode_dialogue(
        self,
        *,
        series_id: int | None = None,
        anilist_id: int | None = None,
        episode_number: int | None = None,
        primary_lang: Literal["subJa", "subEn", "subRu", "subUk"] = "subJa",
        secondary_lang: Literal["subRu", "subEn", "subJa", "subUk"] | None = None,
        translation_id: int | None = None,
        author_pattern: str | None = None,
        at_time: str | None = None,
        around_line: int | None = None,
        context_lines: int = 12,
        offset: int = 0,
        limit: int = 80,
        fetch_all: bool = False,
        path_only: bool = False,
        include_signs: bool = False,
        output_format: Literal["compact", "json"] = "json",
    ) -> dict[str, Any]:
        """Fetch cleaned episode subtitles with optional dual-sub alignment & windowing."""
        translations: list[Translation] = []
        ep_id = 0
        resolved_sid = series_id or 0
        resolved_ep_num = episode_number

        if translation_id is not None and series_id is None:
            primary_tr = await self.a365.get_translation_by_id(translation_id)
            resolved_sid = int(primary_tr.series_id or 0)
            ep_id = int(primary_tr.episode_id or 0)
            if resolved_ep_num is None and primary_tr.episode is not None:
                resolved_ep_num = parse_main_episode_int(primary_tr.episode)
            if anilist_id is None and primary_tr.series is not None:
                anilist_id = primary_tr.series.anilist_id
            doc, primary_lines = await self.ensure_indexed(
                primary_tr,
                anilist_id=anilist_id,
                episode_int=resolved_ep_num,
                include_signs=include_signs,
                require_raw_file=path_only,
            )
            if secondary_lang and not path_only and ep_id:
                translations = await self.a365.get_translations_for_episodes([ep_id])
        else:
            if series_id is None or episode_number is None:
                raise ValueError("Provide series_id + episode_number or explicit translation_id.")
            series = await self.a365.get_series_by_id(series_id)
            episodes = series.episodes or []
            ep = next((e for e in episodes if parse_main_episode_int(e) == episode_number), None)
            if ep is None:
                raise ValueError(
                    f"Episode {episode_number} not found in Anime365 series {series_id}."
                )
            ep_id = int(ep.id)
            translations = await self.a365.get_translations_for_episodes([ep_id])

            if translation_id is not None:
                primary_tr = next((t for t in translations if int(t.id) == translation_id), None)
                if primary_tr is None:
                    primary_tr = await self.a365.get_translation_by_id(translation_id)
                doc, primary_lines = await self.ensure_indexed(
                    primary_tr,
                    anilist_id=anilist_id,
                    episode_int=episode_number,
                    include_signs=include_signs,
                    require_raw_file=path_only,
                )
            else:
                candidates = self.rank_subtitle_translations(
                    translations,
                    lang_type=primary_lang,
                    author_pattern=author_pattern,
                )
                if author_pattern:
                    matched = [
                        t
                        for t in candidates
                        if author_matches_text(t.authors_summary, t.authors_list, author_pattern)
                    ]
                    if not matched:
                        avail_authors = sorted(
                            {t.authors_summary for t in candidates if t.authors_summary}
                        )
                        raise ValueError(
                            f"No {primary_lang} subtitles matching author '{author_pattern}' on "
                            f"ep {episode_number} of series {series_id}. Available: {avail_authors}"
                        )
                    candidates = matched
                resolved_primary = await self.ensure_first_available(
                    candidates,
                    anilist_id=anilist_id,
                    episode_int=episode_number,
                    include_signs=include_signs,
                    require_raw_file=path_only,
                )
                if resolved_primary is None:
                    avail = sorted(
                        {t.type for t in translations if t.type and t.type.startswith("sub")}
                    )
                    raise ValueError(
                        f"No downloadable {primary_lang} softsubs on ep {episode_number} "
                        f"of series {series_id}. Available sub types: {avail}"
                    )
                primary_tr, doc, primary_lines = resolved_primary

        if path_only:
            raw_path = doc.get("raw_path")
            if not raw_path or not Path(str(raw_path)).is_file():
                raise ValueError(
                    f"Subtitle file for translation {int(primary_tr.id)} is not cached on disk."
                )
            return {
                "series_id": resolved_sid,
                "anilist_id": anilist_id,
                "episode_number": resolved_ep_num,
                "episode_id": ep_id,
                "translation_id": int(primary_tr.id),
                "lang": primary_tr.type,
                "quality_type": primary_tr.quality_type,
                "authors": primary_tr.authors_summary,
                "raw_path": str(raw_path),
                "total_lines": len(primary_lines),
            }

        sec_doc: dict[str, Any] | None = None
        working_lines: list[dict[str, Any]]
        if secondary_lang and secondary_lang != primary_tr.type:
            sec_candidates = self.rank_subtitle_translations(
                translations,
                lang_type=secondary_lang,
                preferred_quality=primary_tr.quality_type,
            )
            resolved_sec = await self.ensure_first_available(
                sec_candidates,
                anilist_id=anilist_id,
                episode_int=resolved_ep_num,
                include_signs=include_signs,
            )
            if resolved_sec is not None:
                _, sec_doc, sec_lines = resolved_sec
                working_lines = pair_dual_lines(primary_lines, sec_lines)
            else:
                working_lines = [
                    {**line, "timestamp": format_ms(int(line["start_ms"]))}
                    for line in primary_lines
                ]
        else:
            working_lines = [
                {**line, "timestamp": format_ms(int(line["start_ms"]))} for line in primary_lines
            ]

        total = len(working_lines)
        if at_time is not None:
            target_ms = parse_timestamp_to_ms(at_time)
            center = min(
                range(total),
                key=lambda i: abs(int(working_lines[i]["start_ms"]) - target_ms),
                default=0,
            )
            start = max(0, center - context_lines)
            end = min(total, center + context_lines + 1)
        elif around_line is not None:
            start = max(0, around_line - context_lines)
            end = min(total, around_line + context_lines + 1)
        elif fetch_all:
            start = max(0, offset)
            end = total
        else:
            start = max(0, offset)
            end = min(total, start + max(1, min(limit, 250)))

        window_lines = working_lines[start:end]
        window_meta = {
            "start_line": start,
            "end_line": end,
            "total_lines": total,
            "has_more": end < total,
            "next_offset": end if end < total else None,
        }
        sec_meta = (
            {
                "translation_id": sec_doc["translation_id"],
                "lang": sec_doc["lang"],
                "quality_type": sec_doc.get("quality_type"),
                "authors": sec_doc.get("authors"),
                "raw_path": sec_doc.get("raw_path"),
                "timing_matched": sec_doc.get("quality_type") == primary_tr.quality_type,
            }
            if sec_doc
            else None
        )

        if output_format == "compact":
            formatted: list[str] = []
            for row in window_lines:
                sec_txt = row.get("secondary_text")
                line_s = f"{row['timestamp']} [{row['line_index']}] {row['text']}"
                if sec_txt:
                    line_s = f"{line_s} || {sec_txt}"
                formatted.append(line_s)
            return {
                "series_id": resolved_sid,
                "anilist_id": anilist_id,
                "episode_number": resolved_ep_num,
                "episode_id": ep_id,
                "primary": {
                    "translation_id": int(primary_tr.id),
                    "lang": primary_tr.type,
                    "quality_type": primary_tr.quality_type,
                    "authors": primary_tr.authors_summary,
                    "raw_path": doc.get("raw_path"),
                },
                "secondary": sec_meta,
                "window": window_meta,
                "lines_text": "\n".join(formatted),
            }

        return {
            "series_id": resolved_sid,
            "anilist_id": anilist_id,
            "episode_number": resolved_ep_num,
            "episode_id": ep_id,
            "primary": {
                "translation_id": int(primary_tr.id),
                "lang": primary_tr.type,
                "quality_type": primary_tr.quality_type,
                "authors": primary_tr.authors_summary,
                "ass_url": self.a365.public_subtitle_url(int(primary_tr.id), "ass"),
                "vtt_url": self.a365.public_subtitle_url(int(primary_tr.id), "vtt"),
                "raw_path": doc.get("raw_path"),
            },
            "secondary": sec_meta,
            "window": window_meta,
            "lines": window_lines,
        }

    async def audit_episode_subtitles(
        self,
        *,
        series_id: int | None = None,
        anilist_id: int | None = None,
        episode_number: int | None = None,
        lang: Literal["subRu", "subEn", "subJa", "subUk"] = "subRu",
        ref_lang: Literal["subEn", "subJa", "subRu", "subUk"] | None = "subEn",
        translation_ids: list[int] | None = None,
        max_tracks: int = 12,
        gap_sec: int = 45,
        samples: int = 6,
    ) -> dict[str, Any]:
        """Audit all subtitle tracks for an episode (stats, gaps, ads, dupes, samples)."""
        resolved_sid = series_id or 0
        resolved_ep_num = episode_number
        ep_id = 0
        all_ep_translations: list[Translation] = []

        if translation_ids:
            dedup_tids = list(dict.fromkeys(translation_ids))
            total_matching = len(dedup_tids)
            candidates = await asyncio.gather(
                *(self.a365.get_translation_by_id(tid) for tid in dedup_tids[:max_tracks])
            )
            candidates_list = list(candidates)
            if candidates_list:
                first_tr = candidates_list[0]
                if not resolved_sid and first_tr.series_id:
                    resolved_sid = int(first_tr.series_id)
                if not ep_id and first_tr.episode_id:
                    ep_id = int(first_tr.episode_id)
                if resolved_ep_num is None and first_tr.episode is not None:
                    resolved_ep_num = parse_main_episode_int(first_tr.episode)
                if anilist_id is None and first_tr.series is not None:
                    anilist_id = first_tr.series.anilist_id
        else:
            if series_id is None or episode_number is None:
                raise ValueError("Provide series_id + episode_number or explicit translation_ids.")
            series = await self.a365.get_series_by_id(series_id)
            episodes = series.episodes or []
            ep = next((e for e in episodes if parse_main_episode_int(e) == episode_number), None)
            if ep is None:
                raise ValueError(
                    f"Episode {episode_number} not found in Anime365 series {series_id}."
                )
            ep_id = int(ep.id)
            all_ep_translations = await self.a365.get_translations_for_episodes([ep_id])
            ranked = self.rank_subtitle_translations(all_ep_translations, lang_type=lang)
            total_matching = len(ranked)
            candidates_list = ranked[:max_tracks]

        if not candidates_list:
            raise ValueError(
                f"{lang} subtitle tracks not found for series {resolved_sid} "
                f"episode {resolved_ep_num}."
            )

        audited_types = {str(t.type) for t in candidates_list if t.type}
        if translation_ids:
            effective_lang = (
                next(iter(audited_types))
                if len(audited_types) == 1
                else ("mixed" if audited_types else lang)
            )
        else:
            effective_lang = lang

        skip_ref = (not translation_ids and ref_lang == lang) or (
            bool(translation_ids) and audited_types == {ref_lang}
        )
        if translation_ids and ref_lang and not skip_ref and ep_id:
            all_ep_translations = await self.a365.get_translations_for_episodes(
                [ep_id], translation_type=ref_lang
            )

        gap_threshold_ms = max(10, gap_sec) * 1000
        sem = asyncio.Semaphore(4)

        async def _audit_one(
            tr: Translation,
        ) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
            tid = int(tr.id)
            base_row: dict[str, Any] = {
                "translation_id": tid,
                "authors": tr.authors_summary,
                "type": tr.type,
                "quality_type": tr.quality_type,
                "height": tr.height,
            }
            tr_ep_num = (
                parse_main_episode_int(tr.episode)
                if tr.episode is not None
                else (None if translation_ids else resolved_ep_num)
            )
            tr_al_id = (
                tr.series.anilist_id
                if tr.series is not None and tr.series.anilist_id is not None
                else (None if translation_ids else anilist_id)
            )
            async with sem:
                try:
                    doc, _ = await self.ensure_indexed(
                        tr,
                        anilist_id=tr_al_id,
                        episode_int=tr_ep_num,
                        include_signs=False,
                        require_raw_file=True,
                    )
                    raw_path_str = doc.get("raw_path")
                    if not raw_path_str or not Path(str(raw_path_str)).is_file():
                        raise ValueError("Cached subtitle file unavailable.")
                    raw_file = Path(str(raw_path_str))
                    fmt_ext = raw_file.suffix.lstrip(".") or None
                    raw_text = raw_file.read_text(encoding="utf-8", errors="replace")
                    metrics, dialogue_lines, norm_text = analyze_raw_subtitle_metrics(
                        raw_text, fmt=fmt_ext, gap_threshold_ms=gap_threshold_ms
                    )
                    base_row.update(
                        {
                            "status": "ok",
                            "format": fmt_ext,
                            "raw_path": str(raw_file),
                            **metrics,
                            "duplicate_of": None,
                            "similarity_pct": None,
                        }
                    )
                    return base_row, dialogue_lines, norm_text
                except Exception as exc:
                    base_row.update(
                        {
                            "status": "hardsub_or_unavailable",
                            "error": str(exc)[:180],
                        }
                    )
                    return base_row, [], ""

        results = await asyncio.gather(*(_audit_one(tr) for tr in candidates_list))
        track_rows, track_lines_by_tid, duplicate_target_by_tid = _detect_duplicate_tracks(
            list(results)
        )

        # Optional reference track (e.g., subEn / subJa) for aligned side-by-side samples.
        ref_meta: dict[str, Any] | None = None
        ref_lines: list[dict[str, Any]] = []
        if ref_lang and not skip_ref and all_ep_translations:
            ref_candidates = self.rank_subtitle_translations(
                all_ep_translations, lang_type=ref_lang
            )
            ref_hit = await self.ensure_first_available(
                ref_candidates,
                anilist_id=anilist_id,
                episode_int=resolved_ep_num,
                include_signs=False,
                require_raw_file=True,
            )
            if ref_hit is not None:
                ref_tr, ref_doc, ref_lines = ref_hit
                ref_raw_str = ref_doc.get("raw_path")
                if ref_raw_str:
                    ref_raw_file = Path(str(ref_raw_str))
                    if ref_raw_file.is_file():
                        ref_fmt = ref_raw_file.suffix.lstrip(".") or None
                        with contextlib.suppress(Exception):
                            ref_lines, _ = parse_and_clean_subtitles(
                                ref_raw_file.read_text(encoding="utf-8", errors="replace"),
                                include_signs=False,
                                fmt=ref_fmt,
                            )
                ref_meta = {
                    "translation_id": int(ref_tr.id),
                    "lang": ref_tr.type,
                    "quality_type": ref_tr.quality_type,
                    "authors": ref_tr.authors_summary,
                    "dialogue_lines": len(ref_lines),
                    "raw_path": ref_raw_str,
                }

        aligned_samples = _build_aligned_samples(
            track_rows,
            track_lines_by_tid,
            duplicate_target_by_tid,
            ref_lines=ref_lines,
            samples=samples,
        )

        return {
            "series_id": resolved_sid,
            "anilist_id": anilist_id,
            "episode_number": resolved_ep_num,
            "episode_id": ep_id,
            "lang": effective_lang,
            "reference": ref_meta,
            "tracks_total": total_matching,
            "tracks_audited": len(track_rows),
            "tracks": track_rows,
            "samples": aligned_samples,
        }

    # ----- AniSkip OP/ED Chapters -----

    async def get_aniskip_times(
        self, mal_id: int, episode_number: int, *, episode_length: float = 0.0
    ) -> list[dict[str, Any]]:
        """Query public AniSkip v2 API for OP/ED/recap timestamps."""
        client = self._http or httpx.AsyncClient(timeout=10.0)
        owns = self._http is None
        try:
            url = f"{ANISKIP_BASE}/{mal_id}/{episode_number}"
            params = [
                ("types[]", "op"),
                ("types[]", "ed"),
                ("types[]", "mixed-op"),
                ("types[]", "mixed-ed"),
                ("types[]", "recap"),
                ("episodeLength", str(episode_length)),
            ]
            resp = await client.get(url, params=tuple(params))
            if resp.status_code != 200:
                return []
            body = resp.json()
            if not body.get("found"):
                return []
            out: list[dict[str, Any]] = []
            for item in body.get("results") or []:
                interval = item.get("interval") or {}
                out.append(
                    {
                        "skip_type": item.get("skipType"),
                        "start_sec": interval.get("startTime"),
                        "end_sec": interval.get("endTime"),
                        "start_formatted": format_ms(
                            int(float(interval.get("startTime", 0)) * 1000)
                        ),
                        "end_formatted": format_ms(int(float(interval.get("endTime", 0)) * 1000)),
                    }
                )
            return out
        except Exception:
            return []
        finally:
            if owns:
                await client.aclose()

    # ----- AnkiConnect & Vocabulary Difficulty (i+1) -----

    async def _ankiconnect(self, action: str, params: dict[str, Any] | None = None) -> Any:
        client = self._http or httpx.AsyncClient(timeout=8.0)
        owns = self._http is None
        try:
            resp = await client.post(
                self.settings.ankiconnect_url,
                json={"action": action, "version": 6, "params": params or {}},
            )
            resp.raise_for_status()
            data = resp.json()
            if data.get("error"):
                raise RuntimeError(f"AnkiConnect error: {data['error']}")
            return data.get("result")
        finally:
            if owns:
                await client.aclose()

    async def fetch_anki_known_words(
        self,
        *,
        deck_name: str | None = None,
        field_names: list[str] | None = None,
        lang: str = "subJa",
    ) -> tuple[bool, set[str], str | None]:
        """Pull known vocabulary words from local AnkiConnect (graceful if Anki closed)."""
        try:
            query = f'deck:"{deck_name}" -is:new' if deck_name else "-is:new"
            note_ids = await self._ankiconnect("findNotes", {"query": query})
            if not note_ids:
                return True, set(), None
            # Limit to 25k notes to stay responsive.
            sample_ids = note_ids[:25000]
            known: set[str] = set()
            fields_lower = {f.lower() for f in field_names} if field_names else None
            for i in range(0, len(sample_ids), 1000):
                infos = await self._ankiconnect("notesInfo", {"notes": sample_ids[i : i + 1000]})
                for note in infos or []:
                    fields = note.get("fields") or {}
                    for fname, fobj in fields.items():
                        if fields_lower and fname.lower() not in fields_lower:
                            continue
                        if not fields_lower and fname.lower() not in {
                            "word",
                            "expression",
                            "vocab",
                            "front",
                            "kanji",
                            "reading",
                            "term",
                        }:
                            continue
                        val = HTML_TAG_RE.sub("", str(fobj.get("value") or "")).strip()
                        if val:
                            known.add(val.lower() if lang == "subEn" else val)
                            for tok in tokenize_text(val, lang):
                                known.add(tok)
            return True, known, None
        except Exception as exc:
            return False, set(), str(exc)

    def score_lines_difficulty(
        self,
        lines: list[dict[str, Any]],
        *,
        lang: str,
        duration_ms: int,
        known_words: set[str] | None = None,
    ) -> dict[str, Any]:
        """Compute comprehension %, unique words, speech rate, and top unknown words."""
        all_tokens: list[str] = []
        total_chars = 0
        for line in lines:
            text = str(line.get("text") or "")
            total_chars += len(text)
            all_tokens.extend(tokenize_text(text, lang))

        counts = Counter(all_tokens)
        unique_total = len(counts)
        total_tokens = len(all_tokens)
        minutes = max(duration_ms / 60_000.0, 1.0) if duration_ms else max(len(lines) / 15.0, 1.0)
        chars_per_min = round(total_chars / minutes, 1)

        if known_words is not None and total_tokens > 0:
            known_occ = sum(c for tok, c in counts.items() if tok in known_words)
            unknown_counts = Counter(
                {tok: c for tok, c in counts.items() if tok not in known_words}
            )
            known_pct = round(100.0 * known_occ / total_tokens, 1)
            known_unique_pct = (
                round(100.0 * (unique_total - len(unknown_counts)) / unique_total, 1)
                if unique_total
                else 0.0
            )
            # Sweet spot i+1 score peaks at ~92% known coverage.
            i_plus_1_distance = round(abs(known_pct - 92.0), 1)
            top_unknown = [{"word": w, "count": c} for w, c in unknown_counts.most_common(15)]
        else:
            known_pct = None
            known_unique_pct = None
            i_plus_1_distance = None
            top_unknown = [{"word": w, "count": c} for w, c in counts.most_common(15)]

        return {
            "line_count": len(lines),
            "total_tokens": total_tokens,
            "unique_tokens": unique_total,
            "chars_per_min": chars_per_min,
            "known_coverage_pct": known_pct,
            "known_unique_pct": known_unique_pct,
            "i_plus_1_distance": i_plus_1_distance,
            "top_words": top_unknown,
        }

    async def mine_anki_card(
        self,
        *,
        translation_id: int,
        line_index: int | None = None,
        at_time: str | None = None,
        secondary_translation_id: int | None = None,
        deck_name: str = "Anime Mining",
        model_name: str = "Basic",
        front_field: str = "Front",
        back_field: str = "Back",
        tags: list[str] | None = None,
        include_media: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Create a sentence-mining Anki card via AnkiConnect (optional ffmpeg audio/frame)."""
        doc = await self.store.get_subtitle_doc(translation_id)
        if not doc:
            tr = await self.a365.get_translation_by_id(translation_id)
            ep_int = parse_main_episode_int(tr.episode) if tr.episode else None
            al_id = tr.series.anilist_id if tr.series else None
            doc, lines = await self.ensure_indexed(tr, anilist_id=al_id, episode_int=ep_int)
        else:
            lines = await self.store.get_all_subtitle_lines(translation_id)

        if not lines:
            raise ValueError(f"No subtitle lines indexed for translation {translation_id}.")

        if line_index is not None:
            if not (0 <= line_index < len(lines)):
                raise ValueError(f"line_index {line_index} out of range (0..{len(lines) - 1}).")
            chosen = lines[line_index]
        elif at_time is not None:
            target_ms = parse_timestamp_to_ms(at_time)
            chosen = min(lines, key=lambda item: abs(int(item["start_ms"]) - target_ms))
        else:
            raise ValueError("Provide either `line_index` or `at_time` to select the sentence.")

        secondary_text: str | None = None
        if secondary_translation_id is not None:
            sec_doc = await self.store.get_subtitle_doc(secondary_translation_id)
            if not sec_doc:
                sec_tr = await self.a365.get_translation_by_id(secondary_translation_id)
                _, sec_lines = await self.ensure_indexed(sec_tr)
            else:
                sec_lines = await self.store.get_all_subtitle_lines(secondary_translation_id)
            paired = pair_dual_lines([chosen], sec_lines)
            secondary_text = paired[0].get("secondary_text") if paired else None

        audio_tag = ""
        image_tag = ""
        media_note: str | None = None
        if include_media and not dry_run:
            if not shutil.which("ffmpeg"):
                media_note = "ffmpeg not found on PATH; created text-only card."
            elif not self.a365.has_token:
                media_note = "Anime365 token missing; created text-only card."
            else:
                try:
                    embed = await self.a365.get_translation_embed(translation_id)
                    single_streams = [s for s in (embed.stream or []) if len(s.urls) == 1]
                    if single_streams:
                        best_stream = max(single_streams, key=lambda s: int(s.height or 0))
                        audio_tag, image_tag = await self._extract_and_upload_media(
                            best_stream.urls[0],
                            translation_id=translation_id,
                            start_ms=int(chosen["start_ms"]),
                            end_ms=int(chosen["end_ms"]),
                        )
                    else:
                        media_note = "Multipart or unavailable stream; created text-only card."
                except Exception as exc:
                    media_note = f"Media extraction skipped ({exc}); created text-only card."

        series_row = await self.store.lookup_series_by_id(int(doc["series_id"]))
        show_name = (
            (series_row.get("title_romaji") or series_row.get("title_en"))
            if series_row
            else f"Series {doc['series_id']}"
        )
        ep_label = (
            f"Ep {doc['episode_int']}" if doc.get("episode_int") else f"EpID {doc['episode_id']}"
        )
        ts_label = format_ms(int(chosen["start_ms"]))

        front_html = f"{chosen['text']}{('<br>' + audio_tag) if audio_tag else ''}"
        back_parts = []
        if secondary_text:
            back_parts.append(secondary_text)
        if image_tag:
            back_parts.append(image_tag)
        back_parts.append(f"<small>{show_name} — {ep_label} @ {ts_label}</small>")
        back_html = "<br>".join(back_parts)

        note_payload = {
            "deckName": deck_name,
            "modelName": model_name,
            "fields": {front_field: front_html, back_field: back_html},
            "options": {"allowDuplicate": False},
            "tags": list(dict.fromkeys(["anime365", *(tags or [])])),
        }
        if dry_run:
            return {
                "dry_run": True,
                "deck_name": deck_name,
                "model_name": model_name,
                "fields": note_payload["fields"],
                "tags": note_payload["tags"],
                "sentence": chosen["text"],
                "translation": secondary_text,
                "timestamp": ts_label,
                "would_include_media": include_media,
            }
        note_id = await self._ankiconnect("addNote", {"note": note_payload})
        return {
            "note_id": note_id,
            "deck_name": deck_name,
            "sentence": chosen["text"],
            "translation": secondary_text,
            "timestamp": ts_label,
            "included_audio": bool(audio_tag),
            "included_image": bool(image_tag),
            "media_note": media_note,
        }

    async def _extract_and_upload_media(
        self,
        stream_url: str,
        *,
        translation_id: int,
        start_ms: int,
        end_ms: int,
    ) -> tuple[str, str]:
        start_s = max(0.0, (start_ms - 250) / 1000.0)
        duration_s = max(0.8, min(15.0, (end_ms - start_ms + 500) / 1000.0))
        mid_s = start_s + duration_s / 2.0

        with tempfile.TemporaryDirectory(prefix="a365_anki_") as tmp:
            audio_file = Path(tmp) / f"a365_{translation_id}_{start_ms}.mp3"
            img_file = Path(tmp) / f"a365_{translation_id}_{start_ms}.jpg"

            await asyncio.to_thread(
                subprocess.run,
                [
                    "ffmpeg",
                    "-y",
                    "-loglevel",
                    "error",
                    "-ss",
                    f"{start_s:.3f}",
                    "-i",
                    stream_url,
                    "-t",
                    f"{duration_s:.3f}",
                    "-vn",
                    "-acodec",
                    "libmp3lame",
                    "-q:a",
                    "4",
                    str(audio_file),
                ],
                check=True,
                timeout=30,
            )
            await asyncio.to_thread(
                subprocess.run,
                [
                    "ffmpeg",
                    "-y",
                    "-loglevel",
                    "error",
                    "-ss",
                    f"{mid_s:.3f}",
                    "-i",
                    stream_url,
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale=640:-2",
                    "-q:v",
                    "4",
                    str(img_file),
                ],
                check=True,
                timeout=30,
            )
            audio_b64 = base64.b64encode(audio_file.read_bytes()).decode("ascii")
            img_b64 = base64.b64encode(img_file.read_bytes()).decode("ascii")
            await self._ankiconnect(
                "storeMediaFile", {"filename": audio_file.name, "data": audio_b64}
            )
            await self._ankiconnect("storeMediaFile", {"filename": img_file.name, "data": img_b64})
            return f"[sound:{audio_file.name}]", f'<img src="{img_file.name}">'
