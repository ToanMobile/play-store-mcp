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
# The binary is built and hashed in a temporary directory and published to
# OUT_DIR only after the smoke test passes. Publishing removes the old
# checksum first, then renames the new binary and its checksum into place
# (both are staged inside OUT_DIR, so each rename is atomic): an interrupted
# publish leaves a binary without a checksum, which install.sh refuses, never
# a binary next to the wrong checksum. Do not run two builds into the same
# OUT_DIR at once: their publishes can interleave (install.sh then refuses
# the mismatched pair with exit 3).
set -euo pipefail
unset CDPATH  # `cd relative` must not resolve elsewhere or print a path

[[ "$(uname -s)" == "Darwin" ]] || { echo "build.sh: macOS only" >&2; exit 2; }

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
OUT="${1:-$ROOT/dist}"
# Absolute before we cd into the repo, without creating it: OUT_DIR is only
# created when there is a tested binary to publish.
case "$OUT" in /*) ;; *) OUT="$PWD/$OUT" ;; esac
ARCH="$(uname -m)"
NAME="play-store-mcp-macos-$ARCH"
BIN="$OUT/$NAME"
if [[ (-e "$OUT" || -L "$OUT") && ! -d "$OUT" ]]; then
  echo "build.sh: OUT_DIR exists and is not a directory: $OUT" >&2
  exit 2
fi
if [[ -d "$BIN" || -d "$BIN.sha256" ]]; then
  echo "build.sh: $BIN (or its .sha256) is a directory; remove it first" >&2
  exit 2
fi
WORK="$(mktemp -d)"
STAGED_BIN=""
STAGED_SUM=""
cleanup() {
  rm -rf -- "$WORK"
  rm -f -- ${STAGED_BIN:+"$STAGED_BIN"} ${STAGED_SUM:+"$STAGED_SUM"}
}
trap cleanup EXIT

cd -- "$ROOT"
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

if command -v shasum >/dev/null 2>&1; then
  SUM="$(shasum -a 256 -- "$BUILT" | cut -d' ' -f1)"
else
  SUM="$(sha256sum -- "$BUILT" | cut -d' ' -f1)"
fi
mkdir -p -- "$OUT"
STAGED_BIN="$(mktemp "$OUT/.$NAME.XXXXXX")"
STAGED_SUM="$(mktemp "$OUT/.$NAME.sha256.XXXXXX")"
cat -- "$BUILT" > "$STAGED_BIN"
chmod 0755 "$STAGED_BIN"
printf '%s  %s\n' "$SUM" "$NAME" > "$STAGED_SUM"
chmod 0644 "$STAGED_SUM"
rm -f -- "$BIN.sha256"
mv -f -- "$STAGED_BIN" "$BIN"
STAGED_BIN=""
mv -f -- "$STAGED_SUM" "$BIN.sha256"
STAGED_SUM=""

echo "Built $BIN"
echo "  size:   $(du -h -- "$BIN" | cut -f1)"
echo "  sha256: $SUM (written to $BIN.sha256)"
