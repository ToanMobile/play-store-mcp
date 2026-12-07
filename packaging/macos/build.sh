#!/usr/bin/env bash
# Build a single-file macOS binary of play-store-mcp with PyInstaller, then
# smoke-test it over stdio (no credentials needed).
#
#   packaging/macos/build.sh [OUT_DIR]      # default: ./dist
#
# Produces OUT_DIR/play-store-mcp-macos-<arch> (arm64 or x86_64, matching the
# machine it runs on: the native wheels are not universal2) and prints its size
# and SHA-256. The binary is ad-hoc signed by PyInstaller; it is not notarized.
set -euo pipefail

[[ "$(uname -s)" == "Darwin" ]] || { echo "build.sh: macOS only" >&2; exit 2; }

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
OUT="${1:-$ROOT/dist}"
ARCH="$(uname -m)"
NAME="play-store-mcp-macos-$ARCH"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

cd "$ROOT"
uv sync --inexact --extra build --quiet  # --inexact: keep dev extras installed

# --collect-data googleapiclient: the bundled discovery documents (the API
#   surface is built from them at runtime; without them build() hits network).
# --collect-all fastmcp / pydantic_monty: code-mode transform + its sandbox.
# --copy-metadata: packages that read their own version via importlib.metadata.
# Not --collect-all mcp: it imports mcp.cli, which exits without typer.
.venv/bin/pyinstaller \
  --noconfirm --clean --onefile \
  --name "$NAME" \
  --distpath "$OUT" --workpath "$WORK/build" --specpath "$WORK" \
  --collect-data googleapiclient \
  --collect-all fastmcp \
  --collect-all pydantic_monty \
  --copy-metadata fastmcp \
  --copy-metadata mcp \
  --copy-metadata play-store-mcp \
  --copy-metadata google-api-python-client \
  src/play_store_mcp/__main__.py

BIN="$OUT/$NAME"
.venv/bin/python packaging/macos/smoke.py "$BIN"

echo "Built $BIN"
echo "  size:   $(du -h "$BIN" | cut -f1)"
echo "  sha256: $(shasum -a 256 "$BIN" | cut -d' ' -f1)"
