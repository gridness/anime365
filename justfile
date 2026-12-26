set shell := ["zsh", "-cu"]

default:
    @just --list

# Sync dependencies with uv
sync:
    uv sync --dev

# Show authentication, mirror, paths, and SQLite cache status
status:
    uv run anime365 status --text

# Run one-shot dry-run bidirectional sync
sync-preview:
    uv run anime365 sync --dry-run

# Install bundled Agent Skill into ~/.agents/skills/anime365
skill-install:
    uv run anime365 skill install --text

# Install local editable build as global uv tool
install-local:
    uv tool install --force --editable .

# Upgrade global uv tool from PyPI and sync bundled skill
sync-global:
    uv tool install --upgrade --refresh-package anime365-cli --reinstall-package anime365-cli anime365-cli
    anime365 skill install --text
    anime365 --version
    anime365 skill status --text

# Run unit and contract tests (offline)
test *args:
    uv run pytest {{args}}

# Run read-only live API and local tool smoke checks
smoke *args:
    uv run pytest -m live -vv {{args}}

# Run ruff lint checks
lint:
    uv run ruff check .

# Check code formatting without modifying files
fmt-check:
    uv run ruff format --check .

# Format code with ruff
fmt:
    uv run ruff format .

# Run static type checks with ty
typecheck:
    uv run ty check src tests

# Build sdist and wheel
build:
    rm -rf dist
    uv build

# Build and verify wheel contents (bundled SKILL.md, no fastmcp)
build-check: build
    uv run python -c 'import zipfile; from pathlib import Path; wheels = list(Path("dist").glob("*.whl")); assert len(wheels) == 1, wheels; exec("with zipfile.ZipFile(wheels[0]) as zf:\n names = set(zf.namelist())\n assert \"anime365_cli/skills/anime365/SKILL.md\" in names\n meta = zf.read(next(n for n in names if n.endswith(\"/METADATA\"))).decode()\n assert \"fastmcp\" not in meta.lower()\n print(\"Verified wheel:\", wheels[0].name)")'
    rm -rf dist

# Verify uv.lock matches pyproject.toml
lock-check:
    uv lock --check

# Run full offline check suite (matches CI)
check: lock-check fmt-check lint typecheck test build-check

# Install local git pre-push hook running `just check`
install-hooks:
    hook="$(git rev-parse --git-path hooks/pre-push)" && printf '#!/bin/sh\nset -e\njust check\n' > "$hook" && chmod +x "$hook" && echo "Installed $hook"
