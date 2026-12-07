"""Pack a macOS binary into a Claude Desktop bundle (.mcpb).

Usage: python packaging/mcpb/build.py BINARY [OUT_DIR]      # default: ./dist

BINARY is dist/play-store-mcp-macos-<arch> from packaging/macos/build.sh, with
its .sha256 file next to it. The result, OUT_DIR/play-store-mcp-<version>-
macos-<arch>.mcpb, is published only after the binary unpacked from it has
reported this version and passed the smoke test. It works on Macs of that
architecture only: a manifest can name a platform, not an architecture.

Manifest format: https://github.com/anthropics/mcpb/blob/main/MANIFEST.md (0.3).

Exit status: 0 built, 1 a check failed, 2 usage error.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import signal
import sys
import tempfile
import tomllib
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
ENTRY_POINT = "server/play-store-mcp"
BINARY_NAME = re.compile(r"play-store-mcp-macos-(arm64|x86_64)")
_EPOCH = (1980, 1, 1, 0, 0, 0)  # the same input gives the same bundle


class UsageError(Exception):
    """The command was called with something it cannot use."""


class CheckError(Exception):
    """The binary or the bundle did not pass a check."""


def project() -> dict[str, Any]:
    with (ROOT / "pyproject.toml").open("rb") as file:
        data: dict[str, Any] = tomllib.load(file)["project"]
    return data


def manifest(arch: str) -> dict[str, Any]:
    """The bundle's manifest. Options reach the server as environment variables."""
    meta = project()
    return {
        "manifest_version": "0.3",
        "name": "play-store-mcp",
        "display_name": "Play Store MCP",
        "version": meta["version"],
        "description": "Google Play Console data: releases, reviews, vitals, reports, listings.",
        "long_description": (
            "Reads releases, reviews, Android vitals, bulk reports and store listings of your "
            "apps with your own Google service account. Tools that change data stay disabled "
            f"unless you turn them on. This bundle is for Macs with the {arch} architecture."
        ),
        "author": {"name": meta["authors"][0]["name"]},
        "license": meta["license"],
        "keywords": ["google-play", "android", "play-console"],
        "server": {
            "type": "binary",
            "entry_point": ENTRY_POINT,
            "mcp_config": {
                "command": f"${{__dirname}}/{ENTRY_POINT}",
                "args": ["--transport", "stdio"],
                "env": {
                    "GOOGLE_APPLICATION_CREDENTIALS": "${user_config.credentials_file}",
                    "PLAY_STORE_MCP_DEFAULT_PACKAGE": "${user_config.default_package}",
                    "PLAY_STORE_GCS_BUCKET": "${user_config.reports_bucket}",
                    "PLAY_STORE_MCP_ALLOW_WRITES": "${user_config.allow_writes}",
                    "PLAY_STORE_MCP_PUBLIC_STORE": "${user_config.public_store}",
                },
            },
        },
        "tools_generated": True,
        "prompts_generated": True,
        "compatibility": {"platforms": ["darwin"]},
        "user_config": {
            "credentials_file": {
                "type": "file",
                "title": "Service account key",
                "description": (
                    "JSON key file of a Google service account that was invited to your Play "
                    "Console. The file stays where it is; only its path is stored."
                ),
                "required": True,
            },
            "default_package": {
                "type": "string",
                "title": "Default app",
                "description": "Package name used when you do not name an app, e.g. com.example.app",
                "required": False,
                "default": "",
            },
            "reports_bucket": {
                "type": "string",
                "title": "Reports bucket",
                "description": (
                    "For installs, store traffic and earnings. Play Console > Download reports > "
                    "Copy Cloud Storage URI (pubsite_prod_rev_...)"
                ),
                "required": False,
                "default": "",
            },
            "allow_writes": {
                "type": "boolean",
                "title": "Allow changes",
                "description": (
                    "Enables releases, replies, listing changes, refunds and deletions on your "
                    "live apps. Leave off to only read."
                ),
                "required": False,
                "default": False,
            },
            "public_store": {
                "type": "boolean",
                "title": "Read public store pages",
                "description": (
                    "Lets the server read the public Play Store pages of any app. See the README "
                    "for the limits."
                ),
                "required": False,
                "default": False,
            },
        },
    }


def _checked_bytes(binary: Path) -> bytes:
    """The binary's content, if it matches the checksum file next to it."""
    sidecar = binary.with_name(f"{binary.name}.sha256")
    if not sidecar.is_file():
        raise CheckError(f"no checksum file {sidecar.name} next to the binary")
    expected = (sidecar.read_bytes().split() or [b""])[0].lower()
    data = binary.read_bytes()
    if hashlib.sha256(data).hexdigest().encode() != expected:
        raise CheckError(f"the binary does not match {sidecar.name}")
    return data


def _write_bundle(target: Path, arch: str, binary: bytes) -> None:
    text = json.dumps(manifest(arch), indent=2, ensure_ascii=False) + "\n"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as bundle:
        for name, data, mode in (
            ("manifest.json", text.encode(), 0o100644),
            (ENTRY_POINT, binary, 0o100755),
        ):
            info = zipfile.ZipInfo(name, _EPOCH)
            info.create_system = 3  # Unix, so that the mode below counts
            info.external_attr = mode << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            bundle.writestr(info, data)


def _smoke(binary: Path) -> list[str]:
    spec = importlib.util.spec_from_file_location(
        "play_store_mcp_smoke", ROOT / "packaging" / "macos" / "smoke.py"
    )
    if spec is None or spec.loader is None:
        raise CheckError("packaging/macos/smoke.py could not be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    errors: list[str] = module.run(str(binary), version=project()["version"])
    return errors


def _test_bundle(bundle: Path) -> None:
    """Unpack the bundle as an installer would; smoke-test its binary."""
    with tempfile.TemporaryDirectory(prefix="play-store-mcp-mcpb-") as directory:
        unpacked = Path(directory) / "play-store-mcp"
        with zipfile.ZipFile(bundle) as archive:
            unpacked.write_bytes(archive.read(ENTRY_POINT))
            unpacked.chmod(archive.getinfo(ENTRY_POINT).external_attr >> 16 & 0o777)
        errors = _smoke(unpacked)
    if errors:
        raise CheckError("the packed binary failed its smoke test: " + "; ".join(errors))


def build(binary: Path, out_dir: Path) -> Path:
    """Create and publish the bundle; return its path."""
    match = BINARY_NAME.fullmatch(binary.name)
    if match is None:
        raise UsageError(f"expected a file named play-store-mcp-macos-<arch>, got {binary.name!r}")
    if not binary.is_file():
        raise UsageError(f"no such file: {binary}")
    if out_dir.exists() and not out_dir.is_dir():
        raise UsageError(f"OUT_DIR is not a directory: {out_dir}")
    data = _checked_bytes(binary)
    target = out_dir / f"play-store-mcp-{project()['version']}-macos-{match[1]}.mcpb"
    out_dir.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix=f".{target.name}.", dir=out_dir)
    os.close(handle)
    staged = Path(name)
    try:
        _write_bundle(staged, match[1], data)
        _test_bundle(staged)
        staged.chmod(0o644)
        staged.replace(target)
    finally:
        staged.unlink(missing_ok=True)
    return target


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) not in (1, 2) or any(a.startswith("-") for a in args):
        print(__doc__, file=sys.stderr)
        return 2
    out_dir = Path(args[1]) if len(args) == 2 else ROOT / "dist"
    try:
        target = build(Path(args[0]), out_dir)
    except UsageError as e:
        print(f"build.py: {e}", file=sys.stderr)
        return 2
    except (CheckError, OSError) as e:
        print(f"build.py: {e}", file=sys.stderr)
        return 1
    print(f"Built {target} ({target.stat().st_size / 1_000_000:.0f} MB)")
    return 0


def _exit_on_signal(signum: int, _frame: object) -> None:
    sys.exit(128 + signum)  # unlike the default action, this runs the cleanup


if __name__ == "__main__":
    for _signal in (signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(_signal) is not signal.SIG_IGN:  # ignored under nohup
            signal.signal(_signal, _exit_on_signal)
    sys.exit(main())
