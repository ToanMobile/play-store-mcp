#!/usr/bin/env bash
# Install a built play-store-mcp macOS binary for the current user.
#
#   packaging/macos/install.sh <path-to-binary> [INSTALL_DIR]   # default: ~/.local/bin
#
# Copies the binary to INSTALL_DIR/play-store-mcp, makes it executable and
# removes the com.apple.quarantine flag that browsers add to downloads (the
# binary is ad-hoc signed, not notarized, so Gatekeeper would otherwise block
# it). Then prints an .mcp.json entry to paste into a project.
set -euo pipefail

SRC="${1:?usage: install.sh <path-to-binary> [INSTALL_DIR]}"
DEST_DIR="${2:-$HOME/.local/bin}"
DEST="$DEST_DIR/play-store-mcp"

[[ -f "$SRC" ]] || { echo "install.sh: no such file: $SRC" >&2; exit 2; }
mkdir -p "$DEST_DIR"
install -m 0755 "$SRC" "$DEST"
xattr -d com.apple.quarantine "$DEST" 2>/dev/null || true

echo "Installed $DEST"
cat <<JSON

Add to a project's .mcp.json (keep the key file outside the repo):

{
  "mcpServers": {
    "play-store": {
      "command": "$DEST",
      "args": ["--transport", "stdio"],
      "env": {
        "GOOGLE_APPLICATION_CREDENTIALS": "/absolute/path/to/service-account.json",
        "PLAY_STORE_MCP_READ_ONLY": "1"
      }
    }
  }
}
JSON
