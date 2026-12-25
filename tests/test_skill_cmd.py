# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""Tests for bundled Agent Skill manager (`anime365 skill status|install|uninstall|print`)."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from anime365_cli import __version__
from anime365_cli.cli import app
from anime365_cli.skill_cmd import resolve_target_dirs

runner = CliRunner()


def test_skill_target_resolution(tmp_path: Path) -> None:
    assert resolve_target_dirs("agents", home=tmp_path) == [
        ("agents", tmp_path / ".agents" / "skills" / "anime365")
    ]
    all_targets = resolve_target_dirs("all", home=tmp_path)
    assert [label for label, _ in all_targets] == ["agents", "claude", "codex"]
    custom = resolve_target_dirs("agents", custom_dir=tmp_path / "custom-dir")
    assert custom == [("custom", (tmp_path / "custom-dir").resolve())]


def test_skill_lifecycle_and_tamper_protection(tmp_path: Path) -> None:
    skill_dir = tmp_path / "skills" / "anime365"

    # 1. print returns bundled SKILL.md
    pr = runner.invoke(app, ["skill", "print"])
    assert pr.exit_code == 0
    assert "name: anime365" in pr.stdout
    assert f'version: "{__version__}"' in pr.stdout

    # 2. status before install -> not_installed
    st0 = runner.invoke(app, ["skill", "status", "--dir", str(skill_dir)])
    assert st0.exit_code == 0
    assert json.loads(st0.stdout)["targets"][0]["state"] == "not_installed"

    # 3. install -> installed, second install -> unchanged
    inst1 = runner.invoke(app, ["skill", "install", "--dir", str(skill_dir)])
    assert inst1.exit_code == 0
    assert json.loads(inst1.stdout)["results"][0]["action"] == "installed"
    assert (skill_dir / "SKILL.md").is_file()

    inst2 = runner.invoke(app, ["skill", "install", "--dir", str(skill_dir)])
    assert inst2.exit_code == 0
    assert json.loads(inst2.stdout)["results"][0]["action"] == "unchanged"

    st1 = runner.invoke(app, ["skill", "--dir", str(skill_dir)])
    assert st1.exit_code == 0
    assert json.loads(st1.stdout)["targets"][0]["state"] == "installed"

    # 4. Outdated version is detected and cleanly upgraded without --force
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text(
        skill_file.read_text(encoding="utf-8").replace(
            f'version: "{__version__}"', 'version: "0.0.1"'
        ),
        encoding="utf-8",
    )
    st_old = runner.invoke(app, ["skill", "status", "--dir", str(skill_dir)])
    assert json.loads(st_old.stdout)["targets"][0]["state"] == "outdated"

    inst_up = runner.invoke(app, ["skill", "install", "--dir", str(skill_dir)])
    assert inst_up.exit_code == 0
    assert json.loads(inst_up.stdout)["results"][0]["action"] == "installed"

    # 5. Local edit (same version, different hash) -> modified -> blocked unless --force
    skill_file.write_text(
        skill_file.read_text(encoding="utf-8") + "\n# local user tweak\n",
        encoding="utf-8",
    )
    st_mod = runner.invoke(app, ["skill", "status", "--dir", str(skill_dir)])
    assert json.loads(st_mod.stdout)["targets"][0]["state"] == "modified"

    blocked_inst = runner.invoke(app, ["skill", "install", "--dir", str(skill_dir)])
    assert blocked_inst.exit_code == 2
    assert "modified locally" in blocked_inst.stderr

    blocked_rm = runner.invoke(app, ["skill", "uninstall", "--dir", str(skill_dir)])
    assert blocked_rm.exit_code == 2

    forced_rm = runner.invoke(app, ["skill", "uninstall", "--dir", str(skill_dir), "--force"])
    assert forced_rm.exit_code == 0
    assert json.loads(forced_rm.stdout)["results"][0]["removed"] is True
    assert not skill_file.exists()
    assert not skill_dir.exists()
