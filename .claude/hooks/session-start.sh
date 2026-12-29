#!/usr/bin/env bash
# SessionStart hook: prepare an ARTEMIS session in Claude Code on the web so
# `uv run python scripts/check_docs.py`, `scripts/check_conventions.py` and
# `uv run ruff check .` work without network access to hosts outside the sandbox
# egress policy.
#
# Safe to re-run: every step is idempotent.
set -euo pipefail

repo_root="${CLAUDE_PROJECT_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
cd "$repo_root"

log() { printf 'session-start: %s\n' "$1" >&2; }

# Tracked git hooks: pre-commit (files over 99 MiB, ruff, conventions, docs), the
# post-merge uv.lock re-resolve, and pre-push (the committed lockfile matches
# pyproject.toml, then the test suite). Part of the README quickstart; a fresh clone
# does not pick them up on its own. Set on every checkout, local or web: with them
# unset locally, a broken docs reference reached CI on six pushes (Nov 9-16). A clone that
# already points core.hooksPath somewhere else keeps its own setting.
if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  log "not a git checkout; skipping git hooks and the merge driver"
else
  hooks_path="$(git config --get core.hooksPath || true)"
  if [ -z "$hooks_path" ]; then
    log "enabling tracked git hooks"
    git config core.hooksPath .githooks
  elif [ "$hooks_path" -ef .githooks ]; then
    log "tracked git hooks already enabled"
  else
    log "core.hooksPath is '$hooks_path'; leaving it, so the hooks in .githooks will not run"
  fi

  # Merge driver for uv.lock, declared in .gitattributes. Git deliberately
  # refuses to take a driver command from a tracked file — that would let a
  # fetched branch run arbitrary code on merge — so the name in .gitattributes
  # only resolves once the clone maps it to a command here. Same fresh-clone gap
  # as the hooks above, same fix, and listed in the README quickstart alongside
  # it. Without this, .gitattributes is inert and git falls back to the ordinary
  # 3-way merge, so this is a convenience, not a correctness requirement.
  log "registering the uv.lock merge driver"
  git config merge.uv-lock.name "regenerate uv.lock from the merged pyproject.toml"
  git config merge.uv-lock.driver "scripts/merge-uv-lock.sh %O %A %B"
fi

# Local checkouts already have a working environment; only the ephemeral web
# container needs building from scratch.
if [ "${CLAUDE_CODE_REMOTE:-}" != "true" ]; then
  exit 0
fi

# 1. Python environment. `uv sync` also fetches the CPython 3.14 required by
# pyproject.toml, which the base image does not ship.
log "syncing python environment (uv sync)"
uv sync

# 2. DuckDB's sqlite_scanner extension.
#
# research/restart_fidelity/compare_arms.py runs `INSTALL sqlite; LOAD sqlite;`
# to ATTACH FVS SQLite outputs. DuckDB resolves that by downloading from
# extensions.duckdb.org, which the sandbox egress policy denies (403), so the
# arm comparison fails with an HTTPException.
#
# DuckDB publishes the same extension binary on PyPI, which is reachable. Stage
# it into the local extension directory; `INSTALL` then finds it already present
# and skips the download entirely.
#
# The wheel is installed into a throwaway directory rather than the project venv
# so the synced environment keeps matching uv.lock exactly.
log "staging duckdb sqlite_scanner extension"
duckdb_info="$(uv run python -c 'import duckdb; print(duckdb.__version__, duckdb.execute("PRAGMA platform").fetchone()[0])')"
read -r duckdb_version duckdb_platform <<<"$duckdb_info"
extension_dir="${HOME}/.duckdb/extensions/v${duckdb_version}/${duckdb_platform}"

if [ -f "${extension_dir}/sqlite_scanner.duckdb_extension" ]; then
  log "sqlite_scanner already staged for duckdb ${duckdb_version}"
else
  staging="$(mktemp -d)"
  trap 'rm -rf "$staging"' EXIT
  # Version-matched: DuckDB refuses an extension built for another version.
  uv pip install --target "$staging" --quiet \
    "duckdb-extension-sqlite-scanner==${duckdb_version}"
  mkdir -p "$extension_dir"
  cp "${staging}/duckdb_extension_sqlite_scanner/extensions/v${duckdb_version}/sqlite_scanner.duckdb_extension" \
    "$extension_dir/"
  log "staged sqlite_scanner ${duckdb_version} for ${duckdb_platform}"
fi

log "ready"
