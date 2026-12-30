# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""Bidirectional 3-way merge sync engine (Anime365 /api/me/anime-list <-> AniList)."""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from typing import Any, Literal

from anime365_cli.anilist_client import AniListClient
from anime365_cli.anime365_client import (
    Anime365Client,
    AnimeListEntry,
    PersonalListReadStatus,
    PersonalListStatus,
)
from anime365_cli.db import Store
from anime365_cli.resolver import IdResolver

ConflictPolicy = Literal["higher_progress", "anilist_wins", "anime365_wins", "manual"]

AL_TO_A365_STATUS: dict[str, PersonalListStatus] = {
    "CURRENT": "watching",
    "PLANNING": "planned",
    "COMPLETED": "completed",
    "PAUSED": "on_hold",
    "DROPPED": "dropped",
    "REPEATING": "watching",  # Anime365 `rewatching` is read-only.
}

A365_TO_AL_STATUS: dict[str, str] = {
    "watching": "CURRENT",
    "planned": "PLANNING",
    "completed": "COMPLETED",
    "on_hold": "PAUSED",
    "dropped": "DROPPED",
    "rewatching": "REPEATING",
}


def al_score_to_a365(score_raw: int | float | None) -> int:
    if not score_raw:
        return 0
    return max(0, min(10, int(round(float(score_raw) / 10.0))))


def a365_score_to_al_raw(score_10: int | None, *, existing_al_raw: int | None = None) -> int:
    if not score_10:
        return 0
    # Preserve AniList sub-10 precision (e.g. 85 stays 85 if Anime365 still reads 8).
    if existing_al_raw and al_score_to_a365(existing_al_raw) == score_10:
        return int(existing_al_raw)
    return max(0, min(100, int(score_10) * 10))


def _status_equivalent(al_status: str | None, a365_status: PersonalListReadStatus | None) -> bool:
    if not al_status or not a365_status:
        return False
    if al_status == "REPEATING" and a365_status in {"rewatching", "watching"}:
        return True
    return AL_TO_A365_STATUS.get(al_status) == a365_status


def _media_total_episodes(al_entry: dict[str, Any] | None) -> int | None:
    if not al_entry:
        return None
    raw = (al_entry.get("media") or {}).get("episodes")
    return raw if isinstance(raw, int) and raw > 0 else None


def plan_anilist_progress_steps(
    *,
    prev_progress: int,
    prev_status: str | None,
    target_progress: int | None,
    target_status: str | None,
    total_episodes: int | None = None,
) -> list[tuple[int, str | None]]:
    """Return intermediate (progress, status) steps before the final AniList save.

    When progress jumps by >= 2 episodes (x = prev + 1 .. y = target), AniList only
    records `watched episode y` for a single mutation outside the active merge window.
    Sending `x` first (and `y - 1` before completion, or `y` before PAUSED/DROPPED) lets
    AniList merge into `watched episode x - y` (or `x - (y - 1)` + `completed`) in O(1)
    mutations regardless of jump size.
    """
    if target_progress is None:
        return []

    effective_prev = (
        0 if prev_status == "COMPLETED" and target_status == "REPEATING" else max(0, prev_progress)
    )
    if target_progress <= effective_prev + 1:
        return []

    if target_status == "PLANNING":
        return []

    if prev_status == "COMPLETED" and target_status not in {"CURRENT", "REPEATING"}:
        return []

    if prev_status in {"PAUSED", "DROPPED"} and target_status in {None, "PAUSED", "DROPPED"}:
        return []

    if effective_prev == 0 and target_status in {"COMPLETED", "PAUSED", "DROPPED"}:
        return []

    if target_status == "REPEATING" or (target_status is None and prev_status == "REPEATING"):
        step_status: str | None = "REPEATING"
    elif target_status == "CURRENT":
        step_status = "CURRENT"
    elif target_status in {"COMPLETED", "PAUSED", "DROPPED"}:
        step_status = "REPEATING" if prev_status == "REPEATING" else "CURRENT"
    elif prev_status in {None, "PLANNING"}:
        step_status = "CURRENT"
    else:
        step_status = None

    start_ep = effective_prev + 1
    will_complete = target_status == "COMPLETED" or (
        total_episodes is not None and total_episodes > 0 and target_progress >= total_episodes
    )

    if will_complete:
        last_watched = target_progress - 1
        if total_episodes is not None and total_episodes > 0:
            last_watched = min(last_watched, total_episodes - 1)
        if last_watched < start_ep:
            return []
        if last_watched == start_ep:
            return [(start_ep, step_status)]
        return [(start_ep, step_status), (last_watched, step_status)]

    if target_status in {"PAUSED", "DROPPED"}:
        return [(start_ep, step_status), (target_progress, step_status)]

    return [(start_ep, step_status)]


def _planned_progress_sequence(
    intermediate_steps: list[tuple[int, str | None]], target_progress: int | None
) -> list[int]:
    if not intermediate_steps or target_progress is None:
        return []
    seq = [ep for ep, _ in intermediate_steps]
    if seq[-1] != target_progress:
        seq.append(target_progress)
    return seq


class SyncEngine:
    """3-way merge sync between Anime365 Personal List and AniList."""

    def __init__(
        self,
        store: Store,
        a365: Anime365Client,
        anilist: AniListClient,
        resolver: IdResolver,
        *,
        progress_step_delay: float = 0.5,
    ) -> None:
        self.store = store
        self.a365 = a365
        self.anilist = anilist
        self.resolver = resolver
        self.progress_step_delay = max(0.0, progress_step_delay)

    async def _save_anilist_sequential(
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
        prev_progress: int = 0,
        prev_status: str | None = None,
        total_episodes: int | None = None,
        sequential: bool = True,
    ) -> tuple[dict[str, Any], list[int]]:
        """Save an AniList entry, stepping progress jumps so feed renders `watched x - y`."""
        intermediate = (
            plan_anilist_progress_steps(
                prev_progress=prev_progress,
                prev_status=prev_status,
                target_progress=progress,
                target_status=status,
                total_episodes=total_episodes,
            )
            if (sequential and private is not True)
            else []
        )
        for step_ep, step_status in intermediate:
            await self.anilist.save_list_entry(
                media_id,
                status=step_status,
                progress=step_ep,
            )
            if self.progress_step_delay > 0:
                await asyncio.sleep(self.progress_step_delay)

        saved = await self.anilist.save_list_entry(
            media_id,
            status=status,
            progress=progress,
            score_raw=score_raw,
            repeat=repeat,
            priority=priority,
            private=private,
            notes=notes,
            custom_lists=custom_lists,
            started_at=started_at,
            completed_at=completed_at,
        )
        return saved, _planned_progress_sequence(intermediate, progress)

    async def sync(
        self,
        *,
        dry_run: bool = False,
        conflict_policy: ConflictPolicy = "higher_progress",
        direction: Literal["both", "anilist_to_a365", "a365_to_anilist"] = "both",
        prune: bool = False,
        sequential_progress: bool = True,
    ) -> dict[str, Any]:
        """Run bidirectional 3-way merge sync across both personal lists."""
        if prune and direction == "both":
            raise ValueError(
                "`--prune` requires one-way `--direction` (`anilist_to_a365` or `a365_to_anilist`)."
            )
        run_id = uuid.uuid4().hex[:12]

        al_entries = await self.anilist.get_user_lists()
        a365_entries = await self.a365.get_all_my_anime_list()
        baselines = await self.store.get_all_sync_baselines()

        # Bulk-resolve AniList entries -> Anime365 series_id.
        al_pairs = [(int(e["mediaId"]), (e.get("media") or {}).get("idMal")) for e in al_entries]
        al_resolved = await self.resolver.resolve_many_anilist(al_pairs)

        # Build reverse map from Anime365 entries -> anilist_id.
        a365_by_series: dict[int, AnimeListEntry] = {e.series_id: e for e in a365_entries}
        al_by_id: dict[int, dict[str, Any]] = {int(e["mediaId"]): e for e in al_entries}

        # Group AniList IDs by resolved series_id to detect split entries (e.g. AoT 51535).
        series_to_al_ids: dict[int, list[int]] = {}
        for aid, res in al_resolved.items():
            if res.series_id is not None:
                series_to_al_ids.setdefault(res.series_id, []).append(aid)

        # Resolve Anime365-only entries in bulk (SQLite + Fribb + batched AniList MAL lookup).
        a365_only_entries = [e for e in a365_entries if e.series_id not in series_to_al_ids]
        a365_only_resolved_map = await self.resolver.resolve_many_series(
            [e.series_id for e in a365_only_entries]
        )
        unmapped_a365: list[dict[str, Any]] = []
        for entry in a365_only_entries:
            res = a365_only_resolved_map.get(entry.series_id)
            if res and res.anilist_id is not None:
                series_to_al_ids.setdefault(entry.series_id, []).append(res.anilist_id)
            else:
                unmapped_a365.append(
                    {
                        "series_id": entry.series_id,
                        "title": entry.series.title,
                        "status": entry.status,
                        "episodes": entry.episodes,
                    }
                )

        # Also detect multiple Anime365 series mapping to the same AniList ID.
        al_to_series_ids: dict[int, list[int]] = {}
        for sid, aids in series_to_al_ids.items():
            for aid in aids:
                al_to_series_ids.setdefault(aid, []).append(sid)
        duplicate_al_ids = {aid for aid, sids in al_to_series_ids.items() if len(sids) > 1}

        actions: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        unmapped_anilist: list[dict[str, Any]] = []
        split_skipped: list[dict[str, Any]] = []
        unchanged_count = 0

        # Collect unmapped AniList titles.
        for aid, res in al_resolved.items():
            if res.series_id is None:
                media = al_by_id[aid].get("media") or {}
                title = (media.get("title") or {}).get("romaji") or str(aid)
                unmapped_anilist.append(
                    {
                        "anilist_id": aid,
                        "mal_id": media.get("idMal"),
                        "title": title,
                        "status": al_by_id[aid].get("status"),
                        "progress": al_by_id[aid].get("progress"),
                    }
                )

        # Process each mapped series_id.
        for series_id, aids in sorted(series_to_al_ids.items()):
            a365_entry = a365_by_series.get(series_id)
            if len(aids) > 1:
                split_skipped.append(
                    {
                        "series_id": series_id,
                        "anilist_ids": aids,
                        "reason": (
                            "Multiple AniList entries map to one Anime365 series "
                            "(split entry); update individually via update_watch_progress."
                        ),
                    }
                )
                continue

            aid = aids[0]
            if aid in duplicate_al_ids:
                split_skipped.append(
                    {
                        "series_id": series_id,
                        "anilist_ids": [aid],
                        "reason": (
                            f"Multiple Anime365 series ({sorted(al_to_series_ids[aid])}) map to "
                            f"AniList ID {aid}; update individually via update_watch_progress."
                        ),
                    }
                )
                continue
            al_entry = al_by_id.get(aid)
            base = baselines.get((aid, series_id))

            outcome = await self._reconcile_pair(
                run_id=run_id,
                anilist_id=aid,
                series_id=series_id,
                al_entry=al_entry,
                a365_entry=a365_entry,
                base=base,
                dry_run=dry_run,
                conflict_policy=conflict_policy,
                direction=direction,
                prune=prune,
                sequential_progress=sequential_progress,
            )
            kind = outcome["kind"]
            if kind == "noop":
                unchanged_count += 1
            elif kind == "conflict":
                conflicts.append(outcome)
            else:
                actions.append(outcome)

        # In one-way AniList->Anime365 prune mode, unmapped Anime365-only entries are also
        # absent from AniList and should be deleted cleanly inside the same sync run.
        if prune and direction == "anilist_to_a365" and unmapped_a365:
            remaining_unmapped: list[dict[str, Any]] = []
            for row in unmapped_a365:
                sid = int(row["series_id"])
                action: dict[str, Any] = {
                    "kind": "delete_from_a365",
                    "anilist_id": None,
                    "series_id": sid,
                    "title": row["title"],
                    "unmapped": True,
                    "payload": {
                        "status": row["status"],
                        "episodes": row["episodes"],
                    },
                }
                if not dry_run:
                    await self.a365.delete_from_my_anime_list(sid)
                    await self.store.record_sync_audit(
                        run_id, "delete_from_a365", action, series_id=sid
                    )
                actions.append(action)
            unmapped_a365 = remaining_unmapped

        actions_by_kind = dict(sorted(Counter(a["kind"] for a in actions).items()))
        return {
            "run_id": run_id,
            "dry_run": dry_run,
            "conflict_policy": conflict_policy,
            "direction": direction,
            "prune": prune,
            "summary": {
                "anilist_total": len(al_entries),
                "anime365_total": len(a365_entries),
                "applied_or_planned": len(actions),
                "actions_by_kind": actions_by_kind,
                "unchanged": unchanged_count,
                "conflicts": len(conflicts),
                "unmapped_anilist": len(unmapped_anilist),
                "unmapped_anime365": len(unmapped_a365),
                "split_entries_skipped": len(split_skipped),
            },
            "actions": actions,
            "conflicts": conflicts,
            "unmapped_anilist": unmapped_anilist[:50],
            "unmapped_anime365": unmapped_a365[:50],
            "split_entries_skipped": split_skipped,
        }

    async def _reconcile_pair(
        self,
        *,
        run_id: str,
        anilist_id: int,
        series_id: int,
        al_entry: dict[str, Any] | None,
        a365_entry: AnimeListEntry | None,
        base: dict[str, Any] | None,
        dry_run: bool,
        conflict_policy: ConflictPolicy,
        direction: Literal["both", "anilist_to_a365", "a365_to_anilist"],
        prune: bool = False,
        sequential_progress: bool = True,
    ) -> dict[str, Any]:
        # Case 1: Only on AniList -> create on Anime365 (or prune from AniList in a365->al prune).
        if al_entry is not None and a365_entry is None:
            title = ((al_entry.get("media") or {}).get("title") or {}).get("romaji") or str(
                anilist_id
            )
            if direction == "a365_to_anilist":
                if not prune:
                    return {"kind": "noop", "anilist_id": anilist_id, "series_id": series_id}
                action: dict[str, Any] = {
                    "kind": "delete_from_anilist",
                    "anilist_id": anilist_id,
                    "series_id": series_id,
                    "title": title,
                    "payload": {
                        "status": str(al_entry.get("status") or ""),
                        "progress": int(al_entry.get("progress") or 0),
                    },
                }
                if not dry_run:
                    entry_id = al_entry.get("id")
                    if entry_id is None:
                        existing = await self.anilist.get_list_entry_for_media(anilist_id)
                        entry_id = existing.get("id") if existing else None
                    if entry_id is not None:
                        await self.anilist.delete_list_entry(int(entry_id))
                    await self.store.delete_sync_baseline(anilist_id, series_id)
                    await self.store.record_sync_audit(
                        run_id,
                        "delete_from_anilist",
                        action,
                        anilist_id=anilist_id,
                        series_id=series_id,
                    )
                return action
            if base is not None and base.get("base_a365_status") is not None:
                detail = {
                    "kind": "conflict",
                    "anilist_id": anilist_id,
                    "series_id": series_id,
                    "title": title,
                    "reason": (
                        "Entry was previously synced but is now missing on Anime365; "
                        "refusing to auto-delete AniList entry."
                    ),
                }
                if not dry_run:
                    await self.store.record_sync_audit(
                        run_id,
                        "conflict_missing_a365",
                        detail,
                        anilist_id=anilist_id,
                        series_id=series_id,
                    )
                return detail

            target_status = AL_TO_A365_STATUS.get(str(al_entry.get("status")), "planned")
            target_eps = int(al_entry.get("progress") or 0)
            target_score = al_score_to_a365(al_entry.get("score"))
            action = {
                "kind": "create_on_a365",
                "anilist_id": anilist_id,
                "series_id": series_id,
                "title": title,
                "payload": {
                    "status": target_status,
                    "episodes": target_eps,
                    "score": target_score,
                },
            }
            if not dry_run:
                created = await self.a365.upsert_my_anime_list_entry(
                    series_id, status=target_status, episodes=target_eps, score=target_score
                )
                await self._save_baseline(anilist_id, series_id, al_entry, created)
                await self.store.record_sync_audit(
                    run_id, "create_on_a365", action, anilist_id=anilist_id, series_id=series_id
                )
            return action

        # Case 2: Only on Anime365 -> create on AniList (or prune from Anime365 in al->a365 prune).
        if a365_entry is not None and al_entry is None:
            title = a365_entry.series.title
            if direction == "anilist_to_a365":
                if not prune:
                    return {"kind": "noop", "anilist_id": anilist_id, "series_id": series_id}
                action = {
                    "kind": "delete_from_a365",
                    "anilist_id": anilist_id,
                    "series_id": series_id,
                    "title": title,
                    "payload": {
                        "status": a365_entry.status,
                        "episodes": int(a365_entry.episodes),
                    },
                }
                if not dry_run:
                    await self.a365.delete_from_my_anime_list(series_id)
                    await self.store.delete_sync_baseline(anilist_id, series_id)
                    await self.store.record_sync_audit(
                        run_id,
                        "delete_from_a365",
                        action,
                        anilist_id=anilist_id,
                        series_id=series_id,
                    )
                return action
            if base is not None and base.get("base_al_status") is not None:
                detail = {
                    "kind": "conflict",
                    "anilist_id": anilist_id,
                    "series_id": series_id,
                    "title": title,
                    "reason": (
                        "Entry was previously synced but is now missing on AniList; "
                        "refusing to auto-delete Anime365 entry."
                    ),
                }
                if not dry_run:
                    await self.store.record_sync_audit(
                        run_id,
                        "conflict_missing_al",
                        detail,
                        anilist_id=anilist_id,
                        series_id=series_id,
                    )
                return detail

            target_status = A365_TO_AL_STATUS.get(a365_entry.status, "PLANNING")
            target_progress = int(a365_entry.episodes)
            target_score_raw = a365_score_to_al_raw(a365_entry.score)
            planned_steps = (
                _planned_progress_sequence(
                    plan_anilist_progress_steps(
                        prev_progress=0,
                        prev_status=None,
                        target_progress=target_progress,
                        target_status=target_status,
                    ),
                    target_progress,
                )
                if sequential_progress
                else []
            )
            payload: dict[str, Any] = {
                "status": target_status,
                "progress": target_progress,
                "score_raw": target_score_raw,
            }
            if planned_steps:
                payload["progress_steps"] = planned_steps
            action = {
                "kind": "create_on_anilist",
                "anilist_id": anilist_id,
                "series_id": series_id,
                "title": title,
                "payload": payload,
            }
            if not dry_run:
                saved, _ = await self._save_anilist_sequential(
                    anilist_id,
                    status=target_status,
                    progress=target_progress,
                    score_raw=target_score_raw,
                    prev_progress=0,
                    prev_status=None,
                    sequential=sequential_progress,
                )
                await self._save_baseline(anilist_id, series_id, saved, a365_entry)
                await self.store.record_sync_audit(
                    run_id, "create_on_anilist", action, anilist_id=anilist_id, series_id=series_id
                )
            return action

        # Case 3: Exists on BOTH -> 3-way merge.
        assert al_entry is not None and a365_entry is not None
        title = ((al_entry.get("media") or {}).get("title") or {}).get(
            "romaji"
        ) or a365_entry.series.title

        al_status = str(al_entry.get("status") or "PLANNING")
        al_prog = int(al_entry.get("progress") or 0)
        al_score_raw = int(round(float(al_entry.get("score") or 0)))

        a365_status = a365_entry.status
        a365_prog = int(a365_entry.episodes)
        a365_score = int(a365_entry.score)

        al_changed = True
        a365_changed = True
        if base is not None:
            al_changed = (
                base.get("base_al_status") != al_status
                or int(base.get("base_al_progress") or 0) != al_prog
                or int(base.get("base_al_score_raw") or 0) != al_score_raw
            )
            a365_changed = (
                base.get("base_a365_status") != a365_status
                or int(base.get("base_a365_episodes") or 0) != a365_prog
                or int(base.get("base_a365_score") or 0) != a365_score
            )

        already_equal = (
            _status_equivalent(al_status, a365_status)
            and al_prog == a365_prog
            and al_score_to_a365(al_score_raw) == a365_score
        )
        if already_equal:
            if not dry_run and (base is None or al_changed or a365_changed):
                await self._save_baseline(anilist_id, series_id, al_entry, a365_entry)
            return {"kind": "noop", "anilist_id": anilist_id, "series_id": series_id}

        # Single-sided change -> clean fast-forward.
        if al_changed and not a365_changed:
            if direction == "a365_to_anilist":
                return {"kind": "noop", "anilist_id": anilist_id, "series_id": series_id}
            return await self._push_al_to_a365(
                run_id, anilist_id, series_id, title, al_entry, dry_run
            )

        if a365_changed and not al_changed:
            if direction == "anilist_to_a365":
                return {"kind": "noop", "anilist_id": anilist_id, "series_id": series_id}
            return await self._push_a365_to_al(
                run_id,
                anilist_id,
                series_id,
                title,
                al_entry,
                a365_entry,
                dry_run,
                sequential_progress=sequential_progress,
            )

        # Both changed (or initial sync with divergence) -> apply conflict policy.
        if conflict_policy == "anilist_wins" or direction == "anilist_to_a365":
            return await self._push_al_to_a365(
                run_id, anilist_id, series_id, title, al_entry, dry_run
            )
        if conflict_policy == "anime365_wins" or direction == "a365_to_anilist":
            return await self._push_a365_to_al(
                run_id,
                anilist_id,
                series_id,
                title,
                al_entry,
                a365_entry,
                dry_run,
                sequential_progress=sequential_progress,
            )
        if conflict_policy == "manual":
            detail = {
                "kind": "conflict",
                "anilist_id": anilist_id,
                "series_id": series_id,
                "title": title,
                "anilist": {"status": al_status, "progress": al_prog, "score_raw": al_score_raw},
                "anime365": {"status": a365_status, "episodes": a365_prog, "score": a365_score},
                "reason": "Diverged on both platforms under manual conflict policy.",
            }
            if not dry_run:
                await self.store.record_sync_audit(
                    run_id, "conflict_manual", detail, anilist_id=anilist_id, series_id=series_id
                )
            return detail

        # Default policy: `higher_progress` (monotonic progress protection).
        if (al_status == "REPEATING" and a365_status == "completed") or (
            al_status == "COMPLETED" and a365_status == "rewatching"
        ):
            detail = {
                "kind": "conflict",
                "anilist_id": anilist_id,
                "series_id": series_id,
                "title": title,
                "anilist": {"status": al_status, "progress": al_prog, "score_raw": al_score_raw},
                "anime365": {"status": a365_status, "episodes": a365_prog, "score": a365_score},
                "reason": (
                    "Rewatch vs completed divergence cannot be safely merged by higher_progress; "
                    "resolve with --policy anilist_wins|anime365_wins or `anime365 update`."
                ),
            }
            if not dry_run:
                await self.store.record_sync_audit(
                    run_id,
                    "conflict_rewatch_completed",
                    detail,
                    anilist_id=anilist_id,
                    series_id=series_id,
                )
            return detail

        merged_prog = max(al_prog, a365_prog)
        if al_status == "COMPLETED" or a365_status == "completed":
            merged_al_status = "COMPLETED"
        elif al_prog >= a365_prog:
            merged_al_status = al_status
        else:
            merged_al_status = (
                "REPEATING"
                if al_status == "REPEATING"
                else A365_TO_AL_STATUS.get(a365_status, "CURRENT")
            )
        merged_a365_status: PersonalListStatus = AL_TO_A365_STATUS.get(merged_al_status, "watching")

        if al_score_raw > 0:
            merged_al_score = al_score_raw
            merged_a365_score = al_score_to_a365(al_score_raw)
        elif a365_score > 0:
            merged_al_score = a365_score_to_al_raw(a365_score)
            merged_a365_score = a365_score
        else:
            merged_al_score = 0
            merged_a365_score = 0

        need_al = (
            merged_al_status != al_status
            or merged_prog != al_prog
            or merged_al_score != al_score_raw
        )
        need_a365 = (
            not _status_equivalent(merged_al_status, a365_status)
            or merged_prog != a365_prog
            or merged_a365_score != a365_score
        )

        total_episodes = _media_total_episodes(al_entry)
        planned_steps = (
            _planned_progress_sequence(
                plan_anilist_progress_steps(
                    prev_progress=al_prog,
                    prev_status=al_status,
                    target_progress=merged_prog,
                    target_status=merged_al_status,
                    total_episodes=total_episodes,
                ),
                merged_prog,
            )
            if (need_al and sequential_progress)
            else []
        )
        merged_payload: dict[str, Any] = {
            "al_status": merged_al_status,
            "a365_status": merged_a365_status,
            "progress": merged_prog,
            "al_score_raw": merged_al_score,
            "a365_score": merged_a365_score,
        }
        if planned_steps:
            merged_payload["progress_steps"] = planned_steps
        action = {
            "kind": "merge_both",
            "anilist_id": anilist_id,
            "series_id": series_id,
            "title": title,
            "update_anilist": need_al,
            "update_a365": need_a365,
            "merged": merged_payload,
        }
        if not dry_run:
            new_al = al_entry
            new_a365 = a365_entry
            a365_target_status = merged_a365_status
            a365_target_prog = merged_prog
            if need_al:
                new_al, _ = await self._save_anilist_sequential(
                    anilist_id,
                    status=merged_al_status,
                    progress=merged_prog,
                    score_raw=merged_al_score,
                    prev_progress=al_prog,
                    prev_status=al_status,
                    total_episodes=total_episodes,
                    sequential=sequential_progress,
                )
                norm_al_status = str(new_al.get("status") or merged_al_status)
                norm_al_prog = (
                    int(new_al["progress"]) if new_al.get("progress") is not None else merged_prog
                )
                a365_target_status = AL_TO_A365_STATUS.get(norm_al_status, merged_a365_status)
                a365_target_prog = norm_al_prog
                need_a365 = (
                    not _status_equivalent(norm_al_status, a365_status)
                    or a365_target_prog != a365_prog
                    or merged_a365_score != a365_score
                )
                action["update_a365"] = need_a365
                merged_payload["al_status"] = norm_al_status
                merged_payload["a365_status"] = a365_target_status
                merged_payload["progress"] = a365_target_prog
            if need_a365:
                new_a365 = await self.a365.upsert_my_anime_list_entry(
                    series_id,
                    status=a365_target_status,
                    episodes=a365_target_prog,
                    score=merged_a365_score,
                )
            await self._save_baseline(anilist_id, series_id, new_al, new_a365)
            await self.store.record_sync_audit(
                run_id, "merge_both", action, anilist_id=anilist_id, series_id=series_id
            )
        return action

    async def _push_al_to_a365(
        self,
        run_id: str,
        anilist_id: int,
        series_id: int,
        title: str,
        al_entry: dict[str, Any],
        dry_run: bool,
    ) -> dict[str, Any]:
        target_status = AL_TO_A365_STATUS.get(str(al_entry.get("status")), "planned")
        target_eps = int(al_entry.get("progress") or 0)
        target_score = al_score_to_a365(al_entry.get("score"))
        action = {
            "kind": "update_a365",
            "anilist_id": anilist_id,
            "series_id": series_id,
            "title": title,
            "payload": {"status": target_status, "episodes": target_eps, "score": target_score},
        }
        if not dry_run:
            updated = await self.a365.upsert_my_anime_list_entry(
                series_id, status=target_status, episodes=target_eps, score=target_score
            )
            await self._save_baseline(anilist_id, series_id, al_entry, updated)
            await self.store.record_sync_audit(
                run_id, "update_a365", action, anilist_id=anilist_id, series_id=series_id
            )
        return action

    async def _push_a365_to_al(
        self,
        run_id: str,
        anilist_id: int,
        series_id: int,
        title: str,
        al_entry: dict[str, Any],
        a365_entry: AnimeListEntry,
        dry_run: bool,
        *,
        sequential_progress: bool = True,
    ) -> dict[str, Any]:
        al_status_now = str(al_entry.get("status") or "PLANNING")
        al_prog_now = int(al_entry.get("progress") or 0)
        al_score_now = int(round(float(al_entry.get("score") or 0)))
        total_episodes = _media_total_episodes(al_entry)
        target_status = (
            "REPEATING"
            if al_status_now == "REPEATING" and a365_entry.status == "watching"
            else A365_TO_AL_STATUS.get(a365_entry.status, "CURRENT")
        )
        target_progress = int(a365_entry.episodes)
        target_score_raw = a365_score_to_al_raw(a365_entry.score, existing_al_raw=al_score_now)
        planned_steps = (
            _planned_progress_sequence(
                plan_anilist_progress_steps(
                    prev_progress=al_prog_now,
                    prev_status=al_status_now,
                    target_progress=target_progress,
                    target_status=target_status,
                    total_episodes=total_episodes,
                ),
                target_progress,
            )
            if sequential_progress
            else []
        )
        payload: dict[str, Any] = {
            "status": target_status,
            "progress": target_progress,
            "score_raw": target_score_raw,
        }
        if planned_steps:
            payload["progress_steps"] = planned_steps
        action = {
            "kind": "update_anilist",
            "anilist_id": anilist_id,
            "series_id": series_id,
            "title": title,
            "payload": payload,
        }
        if not dry_run:
            saved, _ = await self._save_anilist_sequential(
                anilist_id,
                status=target_status,
                progress=target_progress,
                score_raw=target_score_raw,
                prev_progress=al_prog_now,
                prev_status=al_status_now,
                total_episodes=total_episodes,
                sequential=sequential_progress,
            )
            await self._save_baseline(anilist_id, series_id, saved, a365_entry)
            await self.store.record_sync_audit(
                run_id, "update_anilist", action, anilist_id=anilist_id, series_id=series_id
            )
        return action

    async def _save_baseline(
        self,
        anilist_id: int,
        series_id: int,
        al_entry: dict[str, Any],
        a365_entry: AnimeListEntry,
    ) -> None:
        await self.store.upsert_sync_baseline(
            anilist_id=anilist_id,
            series_id=series_id,
            base_al_status=str(al_entry.get("status") or "PLANNING"),
            base_al_progress=int(al_entry.get("progress") or 0),
            base_al_score_raw=int(round(float(al_entry.get("score") or 0))),
            base_al_updated_at=int(al_entry.get("updatedAt") or 0),
            base_a365_status=a365_entry.status,
            base_a365_episodes=int(a365_entry.episodes),
            base_a365_score=int(a365_entry.score),
            base_a365_updated_at=a365_entry.updated_date_time,
        )

    async def atomic_update(
        self,
        *,
        anilist_id: int | None = None,
        series_id: int | None = None,
        mal_id: int | None = None,
        query: str | None = None,
        status: str | None = None,
        progress: int | None = None,
        score_raw: int | None = None,
        notes: str | None = None,
        repeat: int | None = None,
        priority: int | None = None,
        custom_lists: list[str] | None = None,
        delete: bool = False,
        target: Literal["both", "anilist", "anime365"] = "both",
        dry_run: bool = False,
        sequential_progress: bool = True,
    ) -> dict[str, Any]:
        """Atomically update or delete a show across both AniList and Anime365."""
        resolved = await self.resolver.resolve(
            anilist_id=anilist_id, series_id=series_id, mal_id=mal_id, query=query
        )
        if not resolved.anilist_id and not resolved.series_id:
            raise ValueError("Could not resolve anime on either AniList or Anime365.")

        do_al = (
            target in {"both", "anilist"}
            and resolved.anilist_id is not None
            and self.anilist.has_token
        )
        do_a365 = (
            target in {"both", "anime365"}
            and resolved.series_id is not None
            and self.a365.has_token
        )

        if target == "anilist" and not do_al:
            raise ValueError(
                "AniList target requested, but anilist_id or AniList token is missing."
            )
        if target == "anime365" and not do_a365:
            raise ValueError(
                "Anime365 target requested, but series_id or Anime365 token is missing."
            )
        if not do_al and not do_a365:
            raise ValueError(
                "Neither AniList nor Anime365 is authenticated. Run `anime365 auth anilist` "
                "and/or `anime365 auth anime365`."
            )

        # Normalize status accepted in either AniList or Anime365 vocabulary.
        norm_al_status: str | None = None
        norm_a365_status: PersonalListStatus | None = None
        if status is not None:
            up = status.strip().upper()
            low = status.strip().lower()
            if up in AL_TO_A365_STATUS:
                norm_al_status = up
                norm_a365_status = AL_TO_A365_STATUS[up]
            elif low in A365_TO_AL_STATUS:
                norm_al_status = A365_TO_AL_STATUS[low]
                norm_a365_status = AL_TO_A365_STATUS[norm_al_status]
            else:
                raise ValueError(
                    f"Unknown status '{status}'. Expected AniList "
                    "(CURRENT/PLANNING/COMPLETED/PAUSED/DROPPED/REPEATING) or Anime365 "
                    "(watching/planned/completed/on_hold/dropped)."
                )

        if dry_run:
            a365_progress = progress + resolved.episode_offset if progress is not None else None
            a365_score = al_score_to_a365(score_raw) if score_raw is not None else None
            return {
                "dry_run": True,
                "resolved": resolved.to_dict(),
                "delete": delete,
                "planned": {
                    "anilist": (
                        {
                            "anilist_id": resolved.anilist_id,
                            "action": "delete" if delete else "save",
                            "status": norm_al_status,
                            "progress": progress,
                            "score_raw": score_raw,
                            "notes": notes,
                            "repeat": repeat,
                            "priority": priority,
                            "custom_lists": custom_lists,
                            **(
                                {"sequential_progress": sequential_progress}
                                if not delete and progress is not None
                                else {}
                            ),
                        }
                        if do_al and resolved.anilist_id is not None
                        else None
                    ),
                    "anime365": (
                        {
                            "series_id": resolved.series_id,
                            "action": "delete" if delete else "upsert",
                            "status": norm_a365_status,
                            "episodes": a365_progress,
                            "score": a365_score,
                            "comment": notes,
                        }
                        if do_a365 and resolved.series_id is not None
                        else None
                    ),
                },
            }

        al_result: dict[str, Any] | None = None
        a365_result: dict[str, Any] | None = None
        errors: dict[str, str] = {}

        if delete:
            if do_al and resolved.anilist_id is not None:
                try:
                    existing = await self.anilist.get_list_entry_for_media(resolved.anilist_id)
                    if existing and existing.get("id"):
                        deleted = await self.anilist.delete_list_entry(int(existing["id"]))
                        al_result = {"deleted": deleted, "entry_id": existing["id"]}
                    else:
                        al_result = {"deleted": False, "note": "Not present on AniList"}
                except Exception as exc:
                    errors["anilist"] = str(exc)
            if do_a365 and resolved.series_id is not None:
                try:
                    await self.a365.delete_from_my_anime_list(resolved.series_id)
                    a365_result = {"deleted": True, "series_id": resolved.series_id}
                except Exception as exc:
                    errors["anime365"] = str(exc)
            if (
                target == "both"
                and not errors
                and resolved.anilist_id is not None
                and resolved.series_id is not None
            ):
                await self.store.delete_sync_baseline(resolved.anilist_id, resolved.series_id)
            return {
                "resolved": resolved.to_dict(),
                "deleted": True,
                "anilist": al_result,
                "anime365": a365_result,
                "errors": errors,
            }

        saved_al: dict[str, Any] | None = None
        saved_a365: AnimeListEntry | None = None
        al_progress_steps: list[int] = []

        if do_al and resolved.anilist_id is not None:
            try:
                prev_progress = 0
                prev_status: str | None = None
                total_episodes: int | None = None
                if (
                    sequential_progress
                    and progress is not None
                    and progress >= 2
                    and norm_al_status != "PLANNING"
                ):
                    existing_al = await self.anilist.get_list_entry_for_media(resolved.anilist_id)
                    if existing_al is not None:
                        prev_progress = int(existing_al.get("progress") or 0)
                        prev_status = (
                            str(existing_al["status"]) if existing_al.get("status") else None
                        )
                        total_episodes = _media_total_episodes(existing_al)
                saved_al, al_progress_steps = await self._save_anilist_sequential(
                    resolved.anilist_id,
                    status=norm_al_status,
                    progress=progress,
                    score_raw=score_raw,
                    repeat=repeat,
                    priority=priority,
                    notes=notes,
                    custom_lists=custom_lists,
                    prev_progress=prev_progress,
                    prev_status=prev_status,
                    total_episodes=total_episodes,
                    sequential=sequential_progress,
                )
                al_result = saved_al
            except Exception as exc:
                errors["anilist"] = str(exc)

        if do_a365 and resolved.series_id is not None:
            try:
                a365_progress = progress + resolved.episode_offset if progress is not None else None
                a365_score = al_score_to_a365(score_raw) if score_raw is not None else None
                saved_a365 = await self.a365.upsert_my_anime_list_entry(
                    resolved.series_id,
                    status=norm_a365_status,
                    episodes=a365_progress,
                    score=a365_score,
                    comment=notes,
                )
                a365_result = saved_a365.model_dump(mode="json")
            except Exception as exc:
                errors["anime365"] = str(exc)

        if saved_al and saved_a365 and resolved.anilist_id and resolved.series_id:
            await self._save_baseline(resolved.anilist_id, resolved.series_id, saved_al, saved_a365)

        out: dict[str, Any] = {
            "resolved": resolved.to_dict(),
            "anilist": al_result,
            "anime365": a365_result,
            "errors": errors,
        }
        if al_progress_steps:
            out["anilist_progress_steps"] = al_progress_steps
        return out

    async def batch_atomic_update(
        self,
        *,
        targets: list[dict[str, int]],
        status: str | None = None,
        progress: int | None = None,
        score_raw: int | None = None,
        notes: str | None = None,
        repeat: int | None = None,
        priority: int | None = None,
        custom_lists: list[str] | None = None,
        delete: bool = False,
        target: Literal["both", "anilist", "anime365"] = "both",
        dry_run: bool = False,
        sequential_progress: bool = True,
        concurrency: int = 3,
    ) -> dict[str, Any]:
        """Execute atomic_update across many IDs concurrently inside one shared session."""
        sem = asyncio.Semaphore(max(1, concurrency))
        results: list[dict[str, Any]] = [{} for _ in targets]

        async def _one(idx: int, item: dict[str, int]) -> None:
            async with sem:
                try:
                    res = await self.atomic_update(
                        anilist_id=item.get("anilist_id"),
                        series_id=item.get("series_id"),
                        mal_id=item.get("mal_id"),
                        status=status,
                        progress=progress,
                        score_raw=score_raw,
                        notes=notes,
                        repeat=repeat,
                        priority=priority,
                        custom_lists=custom_lists,
                        delete=delete,
                        target=target,
                        dry_run=dry_run,
                        sequential_progress=sequential_progress,
                    )
                    item_errs = res.get("errors") or {}
                    results[idx] = {"ok": not bool(item_errs), "input": item, **res}
                except Exception as exc:
                    results[idx] = {"ok": False, "input": item, "error": str(exc)}

        await asyncio.gather(*(_one(i, item) for i, item in enumerate(targets)))
        succeeded = sum(1 for r in results if r.get("ok"))
        return {
            "batch": True,
            "dry_run": dry_run,
            "delete": delete,
            "target": target,
            "total": len(targets),
            "succeeded": succeeded,
            "failed": len(targets) - succeeded,
            "results": results,
        }


def _compact_action_line(action: dict[str, Any]) -> str:
    kind = action.get("kind", "action")
    aid = action.get("anilist_id")
    sid = action.get("series_id")
    title = action.get("title") or str(aid or sid)
    if kind in {"delete_from_a365", "delete_from_anilist"}:
        p = action.get("payload") or {}
        ep = p.get("episodes") if "episodes" in p else p.get("progress")
        id_tag = f"[al:{aid}/s:{sid}]" if aid is not None else f"[s:{sid}]"
        return f"{kind} {id_tag} {title} ({p.get('status')} {ep}ep)"
    if kind == "merge_both":
        m = action.get("merged") or {}
        steps = m.get("progress_steps")
        steps_s = f" (steps {'->'.join(str(x) for x in steps)})" if steps else ""
        return (
            f"{kind} [al:{aid}/s:{sid}] {title} -> "
            f"{m.get('al_status')}/{m.get('a365_status')} "
            f"{m.get('progress')}ep ★{m.get('a365_score')}{steps_s}"
        )
    p = action.get("payload") or {}
    ep = p.get("episodes") if "episodes" in p else p.get("progress")
    sc = p.get("score") if "score" in p else p.get("score_raw")
    steps = p.get("progress_steps")
    steps_s = f" (steps {'->'.join(str(x) for x in steps)})" if steps else ""
    return f"{kind} [al:{aid}/s:{sid}] {title} -> {p.get('status')} {ep}ep ★{sc}{steps_s}"


def _compact_conflict_line(conflict: dict[str, Any]) -> str:
    aid = conflict.get("anilist_id")
    sid = conflict.get("series_id")
    title = conflict.get("title") or str(aid or sid)
    al = conflict.get("anilist")
    a3 = conflict.get("anime365")
    if al and a3:
        return (
            f"[al:{aid}/s:{sid}] {title}: "
            f"AL({al.get('status')} {al.get('progress')}ep ★{al.get('score_raw')}) vs "
            f"A365({a3.get('status')} {a3.get('episodes')}ep ★{a3.get('score')})"
        )
    return f"[al:{aid}/s:{sid}] {title}: {conflict.get('reason')}"


def format_sync_result(
    result: dict[str, Any],
    *,
    include_actions: Literal["none", "compact", "full"] = "compact",
    max_actions: int = 25,
    max_conflicts: int = 20,
    max_unmapped: int = 12,
) -> dict[str, Any]:
    """Shrink sync_lists output for MCP context budgets while preserving full summary."""
    if include_actions == "full":
        return result

    base: dict[str, Any] = {
        "run_id": result["run_id"],
        "dry_run": result["dry_run"],
        "conflict_policy": result["conflict_policy"],
        "direction": result["direction"],
        "prune": bool(result.get("prune", False)),
        "summary": result["summary"],
        "split_entries_skipped": result.get("split_entries_skipped") or [],
    }
    if include_actions == "none":
        return base

    actions = result.get("actions") or []
    conflicts = result.get("conflicts") or []
    unm_al = result.get("unmapped_anilist") or []
    unm_a3 = result.get("unmapped_anime365") or []

    base["actions"] = [_compact_action_line(a) for a in actions[:max_actions]]
    if len(actions) > max_actions:
        base["actions_truncated"] = len(actions) - max_actions
    base["conflicts"] = [_compact_conflict_line(c) for c in conflicts[:max_conflicts]]
    if len(conflicts) > max_conflicts:
        base["conflicts_truncated"] = len(conflicts) - max_conflicts
    base["unmapped_anilist"] = [
        f"[al:{u.get('anilist_id')}] {u.get('title')} ({u.get('status')} {u.get('progress')}ep)"
        for u in unm_al[:max_unmapped]
    ]
    if len(unm_al) > max_unmapped:
        base["unmapped_anilist_truncated"] = len(unm_al) - max_unmapped
    base["unmapped_anime365"] = [
        f"[s:{u.get('series_id')}] {u.get('title')} ({u.get('status')} {u.get('episodes')}ep)"
        for u in unm_a3[:max_unmapped]
    ]
    if len(unm_a3) > max_unmapped:
        base["unmapped_anime365_truncated"] = len(unm_a3) - max_unmapped
    return base
