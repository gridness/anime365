# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""Bundled Agent Skill manager (`anime365 skill status|install|uninstall|print`)."""

from __future__ import annotations

import hashlib
import importlib.resources
import re
from pathlib import Path
from typing import Any, Literal

SkillTarget = Literal["agents", "claude", "codex", "all"]

SKILL_NAME = "anime365"
SKILL_FILENAME = "SKILL.md"
_VERSION_RE = re.compile(r'^\s*version:\s*"([^"]+)"', re.MULTILINE)


def get_bundled_skill_text() -> str:
    """Load the bundled SKILL.md from wheel package resources (or repo root in editable mode)."""
    try:
        res = importlib.resources.files("anime365_cli").joinpath(
            f"skills/{SKILL_NAME}/{SKILL_FILENAME}"
        )
        if res.is_file():
            return res.read_text(encoding="utf-8")
    except Exception:
        pass

    repo_fallback = Path(__file__).resolve().parents[2] / "skills" / SKILL_NAME / SKILL_FILENAME
    if repo_fallback.is_file():
        return repo_fallback.read_text(encoding="utf-8")

    raise RuntimeError(f"Bundled {SKILL_FILENAME} is missing from anime365-cli installation.")


def _extract_version(text: str) -> str | None:
    m = _VERSION_RE.search(text)
    return m.group(1) if m else None


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def resolve_target_dirs(
    target: SkillTarget = "agents",
    *,
    custom_dir: Path | None = None,
    home: Path | None = None,
) -> list[tuple[str, Path]]:
    """Map target name or custom dir to (target_label, skill_directory) pairs."""
    if custom_dir is not None:
        return [("custom", custom_dir.expanduser().resolve())]

    base = (home or Path.home()).expanduser().resolve()
    mapping = {
        "agents": base / ".agents" / "skills" / SKILL_NAME,
        "claude": base / ".claude" / "skills" / SKILL_NAME,
        "codex": base / ".codex" / "skills" / SKILL_NAME,
    }
    if target == "all":
        return list(mapping.items())
    return [(target, mapping[target])]


def inspect_skill_status(
    label: str,
    skill_dir: Path,
    *,
    bundled_text: str | None = None,
) -> dict[str, Any]:
    """Return install state (`installed`, `outdated`, `modified`, or `not_installed`)."""
    bundled = bundled_text if bundled_text is not None else get_bundled_skill_text()
    bundled_ver = _extract_version(bundled)
    bundled_hash = _sha256(bundled)
    skill_file = skill_dir / SKILL_FILENAME

    if not skill_file.is_file():
        return {
            "target": label,
            "path": str(skill_file),
            "state": "not_installed",
            "installed_version": None,
            "bundled_version": bundled_ver,
        }

    existing = skill_file.read_text(encoding="utf-8")
    existing_ver = _extract_version(existing)
    if _sha256(existing) == bundled_hash:
        state = "installed"
    elif existing_ver and bundled_ver and existing_ver != bundled_ver:
        state = "outdated"
    else:
        state = "modified"

    return {
        "target": label,
        "path": str(skill_file),
        "state": state,
        "installed_version": existing_ver,
        "bundled_version": bundled_ver,
    }


def install_skill(
    target: SkillTarget = "agents",
    *,
    custom_dir: Path | None = None,
    force: bool = False,
    home: Path | None = None,
) -> list[dict[str, Any]]:
    """Install bundled SKILL.md into target dir(s), protecting local edits unless force=True."""
    bundled = get_bundled_skill_text()
    bundled_ver = _extract_version(bundled)
    results: list[dict[str, Any]] = []

    for label, skill_dir in resolve_target_dirs(target, custom_dir=custom_dir, home=home):
        st = inspect_skill_status(label, skill_dir, bundled_text=bundled)
        if st["state"] == "modified" and not force:
            raise ValueError(
                f"Existing skill at {st['path']} was modified locally. Pass --force to overwrite."
            )
        skill_dir.mkdir(parents=True, exist_ok=True)
        skill_file = skill_dir / SKILL_FILENAME
        tmp = skill_file.with_suffix(".tmp")
        tmp.write_text(bundled, encoding="utf-8")
        tmp.replace(skill_file)
        results.append(
            {
                "target": label,
                "path": str(skill_file),
                "version": bundled_ver,
                "action": "unchanged" if st["state"] == "installed" else "installed",
            }
        )
    return results


def uninstall_skill(
    target: SkillTarget = "agents",
    *,
    custom_dir: Path | None = None,
    force: bool = False,
    home: Path | None = None,
) -> list[dict[str, Any]]:
    """Remove installed SKILL.md (and empty parent dir) from target dir(s)."""
    bundled = get_bundled_skill_text()
    results: list[dict[str, Any]] = []

    for label, skill_dir in resolve_target_dirs(target, custom_dir=custom_dir, home=home):
        st = inspect_skill_status(label, skill_dir, bundled_text=bundled)
        skill_file = skill_dir / SKILL_FILENAME
        if st["state"] == "not_installed":
            results.append({"target": label, "path": str(skill_file), "removed": False})
            continue
        if st["state"] == "modified" and not force:
            raise ValueError(
                f"Existing skill at {st['path']} was modified locally. Pass --force to remove."
            )
        skill_file.unlink()
        if skill_dir.is_dir() and not any(skill_dir.iterdir()):
            skill_dir.rmdir()
        results.append({"target": label, "path": str(skill_file), "removed": True})
    return results
