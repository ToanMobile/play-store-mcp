"""Tests for packaging/mcpb/build.py, with a small stand-in for the binary."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import signal
import stat
import subprocess
import sys
import threading
import tomllib
import zipfile
from pathlib import Path
from typing import Any

import pytest

from play_store_mcp import __version__, server

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "packaging" / "mcpb" / "build.py"
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
BUNDLE = f"play-store-mcp-{VERSION}-macos-arm64.mcpb"


@pytest.fixture
def build() -> Any:
    spec = importlib.util.spec_from_file_location("mcpb_build", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _stand_in(directory: Path, command: str) -> Path:
    path = directory / "play-store-mcp-macos-arm64"
    path.write_text(f"#!/bin/sh\n{command}\n")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    path.with_name(f"{path.name}.sha256").write_text(f"{digest}  {path.name}\n")
    return path


@pytest.fixture
def binary(tmp_path: Path) -> Path:
    return _stand_in(tmp_path, "exit 0")


@pytest.fixture
def out(tmp_path: Path) -> Path:
    return tmp_path / "out"


def _environment(manifest: dict[str, Any], **chosen: Any) -> dict[str, str]:
    """The server's environment after the installer filled in the options."""
    options = manifest["user_config"]
    values = {key: chosen.get(key, option.get("default")) for key, option in options.items()}

    def fill(match: re.Match[str]) -> str:
        value = values[match[1]]
        return str(value).lower() if isinstance(value, bool) else str(value)

    env = manifest["server"]["mcp_config"]["env"]
    return {k: re.sub(r"\$\{user_config\.(\w+)\}", fill, v) for k, v in env.items()}


def test_bundle_content(build: Any, binary: Path, out: Path, monkeypatch: Any) -> None:
    tested: list[tuple[bytes, int]] = []

    def smoke(path: Path) -> list[str]:
        tested.append((path.read_bytes(), stat.S_IMODE(path.stat().st_mode)))
        return []

    monkeypatch.setattr(build, "_smoke", smoke)
    assert build.main([str(binary), str(out)]) == 0
    assert [p.name for p in out.iterdir()] == [BUNDLE]
    assert tested == [(binary.read_bytes(), 0o755)]
    with zipfile.ZipFile(out / BUNDLE) as bundle:
        assert bundle.namelist() == ["manifest.json", "server/play-store-mcp"]
        assert bundle.getinfo("server/play-store-mcp").external_attr >> 16 == 0o100755
        manifest = json.loads(bundle.read("manifest.json"))
    assert manifest["manifest_version"] == "0.3"
    assert manifest["version"] == VERSION
    assert manifest["server"]["type"] == "binary"
    assert manifest["server"]["entry_point"] == "server/play-store-mcp"
    assert manifest["server"]["mcp_config"]["command"] == "${__dirname}/server/play-store-mcp"
    assert manifest["compatibility"]["platforms"] == ["darwin"]
    assert "arm64" in manifest["long_description"]


def test_manifest_has_no_local_path(build: Any) -> None:
    text = json.dumps(build.manifest("arm64"))
    assert str(Path.home()) not in text
    assert str(ROOT) not in text


def test_every_option_is_used_and_every_reference_exists(build: Any) -> None:
    manifest = build.manifest("arm64")
    used = re.findall(r"\$\{user_config\.(\w+)\}", json.dumps(manifest["server"]))
    assert sorted(used) == sorted(manifest["user_config"])
    key = manifest["user_config"]["credentials_file"]
    assert (key["type"], key["required"], "default" in key) == ("file", True, False)
    optional = [o for o in manifest["user_config"].values() if not o["required"]]
    assert len(optional) == 4
    assert all("default" in option for option in optional)


@pytest.mark.parametrize(
    ("chosen", "expected"),
    [
        ({}, "True False None None"),
        ({"allow_writes": True}, "False False None None"),
        ({"public_store": True}, "True True None None"),
        ({"default_package": "com.example.app"}, "True False com.example.app None"),
        ({"reports_bucket": "pubsite_prod_rev_01"}, "True False None pubsite_prod_rev_01"),
    ],
)
def test_options_reach_the_server(build: Any, chosen: dict[str, bool | str], expected: str) -> None:
    options = _environment(build.manifest("arm64"), credentials_file="/key.json", **chosen)
    assert options["GOOGLE_APPLICATION_CREDENTIALS"] == "/key.json"
    inherited = {k: v for k, v in os.environ.items() if not k.startswith(("PLAY_STORE", "GOOGLE"))}
    code = (
        "import os\n"
        "from play_store_mcp import default_package, gcs_reports_client, public_store, reports\n"
        "from play_store_mcp import server\n"
        "try:\n"
        "    bucket = reports.normalize_bucket(os.environ.get(gcs_reports_client.BUCKET_ENV))\n"
        "except reports.ReportError:\n"
        "    bucket = None\n"
        "package = default_package.configured_package()\n"
        "print(server.READ_ONLY, public_store.enabled(), package, bucket)"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        env={**inherited, **options},
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout.strip().splitlines()[-1] == expected


def test_failed_smoke_test_keeps_the_old_bundle(
    build: Any, binary: Path, out: Path, capsys: Any
) -> None:
    out.mkdir()
    (out / BUNDLE).write_text("old")
    assert build.main([str(binary), str(out)]) == 1  # the stand-in is no MCP server
    assert "smoke test" in capsys.readouterr().err
    assert [(p.name, p.read_text()) for p in out.iterdir()] == [(BUNDLE, "old")]


@pytest.mark.parametrize("sidecar", [None, b"", b"0" * 64, b"\xff\xfe"])
def test_binary_must_match_its_checksum(
    build: Any, binary: Path, out: Path, capsys: Any, sidecar: bytes | None
) -> None:
    path = binary.with_name(f"{binary.name}.sha256")
    if sidecar is None:
        path.unlink()
    else:
        path.write_bytes(sidecar)
    assert build.main([str(binary), str(out)]) == 1
    assert ".sha256" in capsys.readouterr().err
    assert not out.exists()


def test_usage_errors(
    build: Any, binary: Path, tmp_path: Path, capsys: Any, monkeypatch: Any
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(build, "_smoke", lambda _path: [])
    other = tmp_path / "something-else"
    other.write_text("x")
    for args in (
        [],
        ["--help"],
        ["a", "b", "c"],
        [str(other)],
        [str(tmp_path / "missing" / binary.name)],
        [str(binary), str(other)],
        [str(binary), "--help"],
    ):
        assert build.main(args) == 2, args
        assert capsys.readouterr().err


def test_same_input_gives_the_same_bundle(
    build: Any, binary: Path, tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setattr(build, "_smoke", lambda _path: [])
    bundles = [build.build(binary, tmp_path / name).read_bytes() for name in ("a", "b")]
    assert bundles[0] == bundles[1]


def test_binary_of_another_version_is_refused(build: Any, monkeypatch: Any) -> None:
    installed = Path(sys.executable).parent / "play-store-mcp"
    monkeypatch.setattr(build, "project", lambda: {"version": __version__})
    assert build._smoke(installed) == []
    monkeypatch.setattr(build, "project", lambda: {"version": "99.0"})
    assert build._smoke(installed) == [f"expected version 99.0, the server reports {__version__}"]


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_killed_build_leaves_no_files(tmp_path: Path, out: Path, signum: signal.Signals) -> None:
    started, temporary = tmp_path / "started", tmp_path / "tmp"
    temporary.mkdir()
    binary = _stand_in(tmp_path, f"touch '{started}'\nexec sleep 60")
    build = subprocess.Popen(
        [sys.executable, str(SCRIPT), str(binary), str(out)],
        env={**os.environ, "TMPDIR": str(temporary)},
    )
    try:
        for _ in range(600):
            if started.exists():
                break
            threading.Event().wait(0.05)  # conftest replaces time.sleep
        assert len(list(out.iterdir())) == 1
        build.send_signal(signum)
        assert build.wait(timeout=30) == 128 + signum
    finally:
        build.kill()
        build.wait()
    assert list(out.iterdir()) == []
    assert list(temporary.iterdir()) == []


def test_server_reports_its_own_version(capsys: Any) -> None:
    assert server.mcp.version == __version__
    with pytest.raises(SystemExit) as done:
        server.main(["--version"])
    assert done.value.code == 0
    assert capsys.readouterr().out == f"play-store-mcp {__version__}\n"
