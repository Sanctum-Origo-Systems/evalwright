#!/usr/bin/env bash
# The one gate: AutoLoop (verify and the mutation gate), CI and the maintainer all run this.
# Rules: offline, no model calls, no secrets, no Docker, under about 3 minutes. Never skip silently.
set -euo pipefail
cd "$(dirname "$0")/.."

# The design documents stay local until the owner publishes them.
tracked_design="$(git ls-files -- docs/design)"
if [ -n "$tracked_design" ]; then
  echo "FAIL: docs/design/ must not be tracked:" >&2
  echo "$tracked_design" >&2
  exit 1
fi

# Shell scripts parse.
for f in scripts/*.sh; do
  [ -e "$f" ] || continue
  bash -n "$f"
done

# Python checks start with the package (FR-0). Until then, say so instead of passing silently.
if [ -f pyproject.toml ]; then
  uv run --locked ruff check
  uv run --locked ruff format --check
  # One process per core, but at most 8: more save little and slow down whatever else is running.
  uv run --locked pytest -q -n auto --maxprocesses 8
else
  echo "SKIP: no pyproject.toml yet; Python checks start with the FR-0 skeleton" >&2
fi
