#!/usr/bin/env bash
# Build a single-file macOS binary of play-store-mcp with PyInstaller, then
# smoke-test it over stdio (no credentials needed).
#
#   packaging/macos/build.sh [OUT_DIR]      # default: ./dist
#
# Produces OUT_DIR/play-store-mcp-macos-<arch> (arm64 or x86_64, matching the
# machine it runs on: the native wheels are not universal2) plus a
# <binary>.sha256 file that install.sh checks. The binary is ad-hoc signed by
# PyInstaller; it is not notarized.
#
# The binary is built in a temporary directory and only moved to OUT_DIR after
# the smoke test passes, so OUT_DIR never holds an untested build.
set -euo pipefail

[[ "$(uname -s)" == "Darwin" ]] || { echo "build.sh: macOS only" >&2; exit 2; }

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
OUT="${1:-$ROOT/dist}"
mkdir -p "$OUT"
OUT="$(cd "$OUT" && pwd)"  # absolute before we cd into the repo
ARCH="$(uname -m)"
NAME="play-store-mcp-macos-$ARCH"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

cd "$ROOT"
# --locked: build exactly what uv.lock pins. --inexact: keep dev extras.
uv sync --locked --inexact --extra build --quiet

# --collect-data googleapiclient: the bundled discovery documents (the API
#   surface is built from them at runtime; without them build() hits network).
# --collect-all fastmcp / pydantic_monty: code-mode transform + its sandbox.
# --copy-metadata: packages that read their own version via importlib.metadata.
# Not --collect-all mcp: it imports mcp.cli, which exits without typer.
.venv/bin/pyinstaller \
  --noconfirm --clean --onefile \
  --name "$NAME" \
  --distpath "$WORK/dist" --workpath "$WORK/build" --specpath "$WORK" \
  --collect-data googleapiclient \
  --collect-all fastmcp \
  --collect-all pydantic_monty \
  --copy-metadata fastmcp \
  --copy-metadata mcp \
  --copy-metadata play-store-mcp \
  --copy-metadata google-api-python-client \
  src/play_store_mcp/__main__.py

BUILT="$WORK/dist/$NAME"
.venv/bin/python packaging/macos/smoke.py "$BUILT"

BIN="$OUT/$NAME"
mv -f "$BUILT" "$BIN"
SUM="$(shasum -a 256 "$BIN" | cut -d' ' -f1)"
printf '%s  %s\n' "$SUM" "$NAME" > "$BIN.sha256"

echo "Built $BIN"
echo "  size:   $(du -h "$BIN" | cut -f1)"
echo "  sha256: $SUM (written to $BIN.sha256)"
