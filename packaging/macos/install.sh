#!/usr/bin/env bash
# Install a built play-store-mcp macOS binary for the current user.
#
#   packaging/macos/install.sh [--sha256 HEX | --skip-checksum] <binary> [INSTALL_DIR]
#
# INSTALL_DIR defaults to ~/.local/bin. The binary is first copied to a private
# staging directory, and that copy is what gets checked and installed, so the
# file cannot be swapped between the check and the install. Its SHA-256 must
# match --sha256 HEX or, failing that, the <binary>.sha256 file build.sh
# writes next to it; with neither, the install is refused unless
# --skip-checksum is given.
#
# --skip-checksum only allows installing when there is no checksum at all: a
# sidecar that is present is still enforced. Only --sha256 with a hash from a
# channel you trust proves the binary is the
# one that was built. A .sha256 file downloaded from the same place as the
# binary only proves the download is intact.
#
# The verified copy is installed atomically (temp file in INSTALL_DIR, then
# rename) as INSTALL_DIR/play-store-mcp with mode 0755, after removing the
# com.apple.quarantine flag browsers add to downloads (the binary is ad-hoc
# signed, not notarized, so Gatekeeper would otherwise block it). Finally an
# .mcp.json entry is printed, with read-only mode on.
#
# Exit codes: 0 ok, 2 usage error, bad path or malformed checksum,
# 3 checksum mismatch.
set -euo pipefail
export LC_ALL=C  # byte-wise character classes and tr ranges
unset CDPATH     # `cd relative` must not resolve elsewhere or print a path

usage() {
  echo "usage: install.sh [--sha256 HEX | --skip-checksum] <binary> [INSTALL_DIR]" >&2
  exit 2
}

# A path starting with "-" would be read as an option by the commands below.
safe_path() {
  case "$1" in
    -*) printf './%s' "$1" ;;
    *) printf '%s' "$1" ;;
  esac
}

EXPECTED=""
EXPECTED_FROM=""
SHA_GIVEN=0
SKIP_CHECKSUM=0
POSITIONAL=()
# Options may come before or after the paths (`install.sh bin --sha256 H`);
# only after `--` is everything a path.
while [[ $# -gt 0 ]]; do
  case "$1" in
    --sha256)
      [[ $# -ge 2 ]] || usage
      # An empty value (e.g. a failed fetch of the trusted hash) must not
      # silently fall back to the sidecar or to no check at all.
      [[ -n "$2" ]] || { echo "install.sh: --sha256 needs a value" >&2; exit 2; }
      EXPECTED="$2"; EXPECTED_FROM="--sha256"; SHA_GIVEN=1; shift 2 ;;
    --skip-checksum) SKIP_CHECKSUM=1; shift ;;
    --help|-h) usage ;;
    --) shift; POSITIONAL+=("$@"); break ;;
    -*) echo "install.sh: unknown option: $1" >&2; usage ;;
    *) POSITIONAL+=("$1"); shift ;;
  esac
done
set -- ${POSITIONAL[@]+"${POSITIONAL[@]}"}
[[ $# -ge 1 && $# -le 2 ]] || usage
if [[ "$SHA_GIVEN" -eq 1 && "$SKIP_CHECKSUM" -eq 1 ]]; then
  echo "install.sh: --sha256 and --skip-checksum are mutually exclusive" >&2
  exit 2
fi

SRC="$(safe_path "$1")"
DEST_DIR="$(safe_path "${2:-$HOME/.local/bin}")"
[[ -f "$SRC" ]] || { echo "install.sh: no such file: $SRC" >&2; exit 2; }

# The install path goes into printed JSON: refuse control characters before
# creating anything; \ and " are escaped below.
if [[ "$DEST_DIR" == *[[:cntrl:]]* || "$PWD" == *[[:cntrl:]]* ]]; then
  echo "install.sh: install path contains control characters" >&2
  exit 2
fi
if [[ -e "$DEST_DIR" && ! -d "$DEST_DIR" ]]; then
  echo "install.sh: INSTALL_DIR exists and is not a directory: $DEST_DIR" >&2
  exit 2
fi

sha256_of() {
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 -- "$1" | cut -d' ' -f1
  else
    sha256sum -- "$1" | cut -d' ' -f1
  fi
}

STAGE="$(mktemp -d)"
TMP_DEST=""
cleanup() {
  rm -rf -- "$STAGE"
  [[ -z "$TMP_DEST" ]] || rm -f -- "$TMP_DEST"
}
trap cleanup EXIT
STAGED="$STAGE/play-store-mcp"
cat -- "$SRC" > "$STAGED"  # private copy: checked and installed from here

if [[ "$SHA_GIVEN" -eq 0 && (-e "$SRC.sha256" || -L "$SRC.sha256") && ! -f "$SRC.sha256" ]]; then
  # Present but not a regular file (directory, FIFO, dangling link): it is
  # still "a sidecar that is present", so never treat it as absent.
  echo "install.sh: checksum file is not a regular file: $SRC.sha256" >&2
  exit 2
fi
if [[ "$SHA_GIVEN" -eq 0 && -f "$SRC.sha256" ]]; then
  # Exactly one line, as shasum writes it: "<64 hex>" optionally followed
  # by two spaces (or " *") and a name, ending in at most one newline.
  SIDECAR="$(cat -- "$SRC.sha256"; printf x)"
  SIDECAR="${SIDECAR%x}"
  SIDECAR_LINE="${SIDECAR%$'\n'}"
  if [[ ! "$SIDECAR_LINE" =~ ^[0-9a-fA-F]{64}((\ \ |\ \*)[^[:cntrl:]]+)?$ ]]; then
    echo "install.sh: malformed checksum file: $SRC.sha256" >&2
    exit 2
  fi
  EXPECTED="${SIDECAR_LINE:0:64}"
  EXPECTED_FROM="$SRC.sha256 (integrity only, not authenticity)"
fi
if [[ -n "$EXPECTED" ]]; then
  EXPECTED="$(printf '%s' "$EXPECTED" | tr 'A-F' 'a-f')"
  [[ "$EXPECTED" =~ ^[0-9a-f]{64}$ ]] || { echo "install.sh: not a SHA-256: $EXPECTED" >&2; exit 2; }
  ACTUAL="$(sha256_of "$STAGED")"
  if [[ "$ACTUAL" != "$EXPECTED" ]]; then
    echo "install.sh: SHA-256 mismatch for $SRC" >&2
    echo "  expected $EXPECTED (from $EXPECTED_FROM)" >&2
    echo "  actual   $ACTUAL" >&2
    exit 3
  fi
  echo "SHA-256 verified against $EXPECTED_FROM: $ACTUAL"
elif [[ "$SKIP_CHECKSUM" -eq 0 ]]; then
  echo "install.sh: no checksum: pass --sha256 HEX, put $SRC.sha256 next to it," >&2
  echo "  or pass --skip-checksum to install an unverified binary" >&2
  exit 2
fi

if ! mkdir -p -- "$DEST_DIR" 2>/dev/null || [[ ! -w "$DEST_DIR" ]]; then
  echo "install.sh: cannot write to INSTALL_DIR: $DEST_DIR" >&2
  exit 2
fi
DEST_DIR="$(cd -- "$DEST_DIR" && pwd)"  # absolute: the printed config needs it
DEST="$DEST_DIR/play-store-mcp"
if [[ -d "$DEST" ]]; then
  echo "install.sh: $DEST is a directory; remove it or pick another INSTALL_DIR" >&2
  exit 2
fi
JSON_DEST="${DEST//\\/\\\\}"
JSON_DEST="${JSON_DEST//\"/\\\"}"

# Same directory as DEST, so the final mv is an atomic rename: a client that
# starts the server mid-install sees the old binary or the new one, never half.
TMP_DEST="$(mktemp "$DEST_DIR/.play-store-mcp.XXXXXX")"
cat -- "$STAGED" > "$TMP_DEST"
chmod 0755 "$TMP_DEST"
xattr -d com.apple.quarantine "$TMP_DEST" 2>/dev/null || true
mv -f -- "$TMP_DEST" "$DEST"
TMP_DEST=""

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
