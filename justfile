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

# Run unit tests
test *args:
    uv run pytest {{args}}

# Run ruff lint checks
lint:
    uv run ruff check .

# Format code with ruff
fmt:
    uv run ruff format .

# Run lint and tests
check: lint test

# Build sdist and wheel
build:
    uv build
