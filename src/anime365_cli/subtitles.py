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
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any, Literal

import httpx
import pysubs2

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
    r"(?:^|[\W_])(sign|signs|op|ed|opening|ending|karaoke|romaji|title|titles|note|notes|"
    r"credit|credits|logo|lyric|lyrics|screen|insert|eyecatch|next|preview|staff|song)(?:$|[\W_])",
    re.IGNORECASE,
)
VECTOR_DRAW_RE = re.compile(r"\\p[1-9]\b")
WHITESPACE_RE = re.compile(r"\s+")
JA_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]+[\u3040-\u309f]*|[\u30a0-\u30ff]{2,}")
EN_TOKEN_RE = re.compile(r"[a-z]+(?:'[a-z]+)?")
HTML_TAG_RE = re.compile(r"<[^>]+>")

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


def format_ms(ms: int) -> str:
    total_sec = max(0, ms) // 1000
    h, rem = divmod(total_sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def parse_timestamp_to_ms(raw: str | int | float) -> int:
    """Parse '14:22', '01:14:22.5', seconds, or milliseconds into milliseconds."""
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val < 0:
            raise ValueError(f"Timestamp must be non-negative: {raw!r}")
        return int(val if val > 10_000 else val * 1000)
    s = raw.strip()
    if ":" not in s:
        val = float(s)
        if val < 0:
            raise ValueError(f"Timestamp must be non-negative: {raw!r}")
        return int(val if val > 10_000 else val * 1000)
    parts = [float(p) for p in s.split(":")]
    if any(p < 0 for p in parts):
        raise ValueError(f"Timestamp must be non-negative: {raw!r}")
    if len(parts) == 2:
        return int((parts[0] * 60 + parts[1]) * 1000)
    if len(parts) == 3:
        return int((parts[0] * 3600 + parts[1] * 60 + parts[2]) * 1000)
    raise ValueError(f"Unrecognized timestamp format: {raw!r}")


def parse_and_clean_subtitles(
    raw_text: str,
    *,
    include_signs: bool = False,
    fmt: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Parse ASS/VTT/SRT with pysubs2, stripping vector drawings, signs, and animation spam."""
    try:
        subs = pysubs2.SSAFile.from_string(raw_text)
    except Exception:
        if fmt:
            subs = pysubs2.SSAFile.from_string(raw_text, format_=fmt)
        else:
            raise
    cleaned: list[dict[str, Any]] = []
    max_end = 0

    for ev in subs.events:
        if ev.is_comment:
            continue
        if VECTOR_DRAW_RE.search(ev.text or ""):
            continue
        style = (ev.style or "").strip()
        if not include_signs and style and SIGN_STYLE_RE.search(style):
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


def tokenize_text(text: str, lang: str) -> list[str]:
    """Tokenize Japanese (optional fugashi, else pure-Python script runs) or English words."""
    if lang.lower().startswith("ja") or lang == "subJa":
        try:
            import fugashi  # type: ignore[import-not-found]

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
            resp = await client.get(url, params=params)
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
