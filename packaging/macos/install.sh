#!/usr/bin/env bash
# Install a built play-store-mcp macOS binary for the current user.
#
#   packaging/macos/install.sh [--sha256 HEX | --skip-checksum] <binary> [INSTALL_DIR]
#
# INSTALL_DIR defaults to ~/.local/bin. The binary's SHA-256 is checked first,
# against --sha256 HEX or else the <binary>.sha256 file build.sh writes next
# to it; with neither, the install is refused unless --skip-checksum is given.
# Then the binary is copied to INSTALL_DIR/play-store-mcp with mode 0755 and
# the com.apple.quarantine flag browsers add to downloads is removed (the
# binary is ad-hoc signed, not notarized, so Gatekeeper would otherwise block
# it). Finally an .mcp.json entry is printed, with read-only mode on.
#
# Exit codes: 0 ok, 2 usage error or missing file, 3 checksum mismatch.
set -euo pipefail
export LC_ALL=C  # byte-wise character classes and tr ranges

usage() {
  echo "usage: install.sh [--sha256 HEX | --skip-checksum] <binary> [INSTALL_DIR]" >&2
  exit 2
}

EXPECTED=""
SKIP_CHECKSUM=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --sha256) [[ $# -ge 2 ]] || usage; EXPECTED="$2"; shift 2 ;;
    --skip-checksum) SKIP_CHECKSUM=1; shift ;;
    --help|-h) usage ;;
    --) shift; break ;;
    -*) echo "install.sh: unknown option: $1" >&2; usage ;;
    *) break ;;
  esac
done
[[ $# -ge 1 && $# -le 2 ]] || usage

SRC="$1"
DEST_DIR="${2:-$HOME/.local/bin}"
[[ -f "$SRC" ]] || { echo "install.sh: no such file: $SRC" >&2; exit 2; }

sha256_of() {
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | cut -d' ' -f1
  else
    sha256sum "$1" | cut -d' ' -f1
  fi
}

if [[ -z "$EXPECTED" && -f "$SRC.sha256" ]]; then
  EXPECTED="$(cut -d' ' -f1 < "$SRC.sha256")"
fi
if [[ -n "$EXPECTED" ]]; then
  EXPECTED="$(printf '%s' "$EXPECTED" | tr 'A-F' 'a-f')"
  [[ "$EXPECTED" =~ ^[0-9a-f]{64}$ ]] || { echo "install.sh: not a SHA-256: $EXPECTED" >&2; exit 2; }
  ACTUAL="$(sha256_of "$SRC")"
  if [[ "$ACTUAL" != "$EXPECTED" ]]; then
    echo "install.sh: SHA-256 mismatch for $SRC" >&2
    echo "  expected $EXPECTED" >&2
    echo "  actual   $ACTUAL" >&2
    exit 3
  fi
  echo "SHA-256 verified: $ACTUAL"
elif [[ "$SKIP_CHECKSUM" -eq 0 ]]; then
  echo "install.sh: no checksum: pass --sha256 HEX, put $SRC.sha256 next to it," >&2
  echo "  or pass --skip-checksum to install an unverified binary" >&2
  exit 2
fi

# The path goes into JSON: refuse control characters (before creating
# anything), escape \ and " below.
if [[ "$DEST_DIR" == *[[:cntrl:]]* || "$PWD" == *[[:cntrl:]]* ]]; then
  echo "install.sh: install path contains control characters" >&2
  exit 2
fi
mkdir -p "$DEST_DIR"
DEST_DIR="$(cd "$DEST_DIR" && pwd)"  # absolute: the printed config needs it
DEST="$DEST_DIR/play-store-mcp"
JSON_DEST="${DEST//\\/\\\\}"
JSON_DEST="${JSON_DEST//\"/\\\"}"

install -m 0755 "$SRC" "$DEST"
xattr -d com.apple.quarantine "$DEST" 2>/dev/null || true

echo "Installed $DEST"
cat <<JSON

Add to a project's .mcp.json (keep the key file outside the repo):

{
  "mcpServers": {
    "play-store": {
      "command": "$JSON_DEST",
      "args": ["--transport", "stdio"],
      "env": {
        "GOOGLE_APPLICATION_CREDENTIALS": "/absolute/path/to/service-account.json",
        "PLAY_STORE_MCP_READ_ONLY": "1"
      }
    }
  }
}
JSON
