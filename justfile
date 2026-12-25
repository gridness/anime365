set shell := ["zsh", "-cu"]

default:
    @just --list

# Sync dependencies with uv
sync:
    uv sync

# Run the MCP server over stdio
run:
    uv run anime365-mcp

# Show authentication and cache status
status:
    uv run anime365-mcp auth status

# Run one-shot dry-run bidirectional sync
sync-preview:
    uv run anime365-mcp sync --dry-run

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
