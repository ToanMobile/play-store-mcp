"""Tests for the macOS packaging scripts in packaging/macos/.

install.sh and build.sh are run for real with bash (build.sh only up to its
OS guard, via a fake ``uname``); smoke.py is run against the console script of
this virtualenv, which is the same server the PyInstaller binary wraps.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PACKAGING = ROOT / "packaging" / "macos"
INSTALL = PACKAGING / "install.sh"
BUILD = PACKAGING / "build.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _run(script: Path, *args: str, cwd: Path, env: dict[str, str] | None = None):
    return subprocess.run(  # noqa: S603 - our own scripts, fixed argv
        ["bash", str(script), *args],
        cwd=cwd,
        env=env if env is not None else {**os.environ, "HOME": str(cwd)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _printed_config(stdout: str) -> dict:
    return json.loads(stdout[stdout.index("\n{") :])


@pytest.fixture
def binary(tmp_path: Path) -> Path:
    path = tmp_path / "play-store-mcp-macos-arm64"
    path.write_bytes(b"#!/bin/sh\necho fake\n")
    path.chmod(0o644)
    return path


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------- install.sh


def test_install_without_arguments_is_a_usage_error(tmp_path):
    result = _run(INSTALL, cwd=tmp_path)
    assert result.returncode == 2
    assert "usage" in result.stderr


def test_install_missing_file_exits_2(tmp_path):
    result = _run(INSTALL, "--skip-checksum", str(tmp_path / "nope"), cwd=tmp_path)
    assert result.returncode == 2
    assert "no such file" in result.stderr


def test_install_refuses_without_any_checksum(tmp_path, binary):
    result = _run(INSTALL, str(binary), "bin", cwd=tmp_path)
    assert result.returncode == 2
    assert "no checksum" in result.stderr
    assert not (tmp_path / "bin").exists()


def test_install_verifies_sidecar_checksum_and_sets_mode(tmp_path, binary):
    Path(f"{binary}.sha256").write_text(f"{_sha(binary)}  {binary.name}\n")
    result = _run(INSTALL, str(binary), "rel/bin", cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert "SHA-256 verified" in result.stdout

    dest = tmp_path / "rel" / "bin" / "play-store-mcp"
    assert dest.read_bytes() == binary.read_bytes()
    assert stat.S_IMODE(dest.stat().st_mode) == 0o755

    server = _printed_config(result.stdout)["mcpServers"]["play-store"]
    # A relative INSTALL_DIR is printed as an absolute command path.
    assert server["command"] == str(dest.resolve())
    assert Path(server["command"]).is_absolute()
    assert server["env"]["PLAY_STORE_MCP_READ_ONLY"] == "1"
    assert server["args"] == ["--transport", "stdio"]


def test_install_accepts_explicit_sha256_in_upper_case(tmp_path, binary):
    result = _run(INSTALL, "--sha256", _sha(binary).upper(), str(binary), "bin", cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "bin" / "play-store-mcp").is_file()


def test_install_checksum_mismatch_exits_3_and_installs_nothing(tmp_path, binary):
    Path(f"{binary}.sha256").write_text("0" * 64 + "  x\n")
    result = _run(INSTALL, str(binary), "bin", cwd=tmp_path)
    assert result.returncode == 3
    assert "mismatch" in result.stderr
    assert not (tmp_path / "bin").exists()


def test_install_rejects_malformed_checksum(tmp_path, binary):
    result = _run(INSTALL, "--sha256", "abc", str(binary), "bin", cwd=tmp_path)
    assert result.returncode == 2
    assert not (tmp_path / "bin").exists()


def test_install_skip_checksum_installs(tmp_path, binary):
    result = _run(INSTALL, "--skip-checksum", str(binary), "bin", cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert "SHA-256 verified" not in result.stdout


def test_install_defaults_to_home_local_bin(tmp_path, binary):
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "HOME": str(home)}
    result = _run(INSTALL, "--skip-checksum", str(binary), cwd=tmp_path, env=env)
    assert result.returncode == 0, result.stderr
    assert (home / ".local" / "bin" / "play-store-mcp").is_file()


def test_install_escapes_json_special_characters_in_path(tmp_path, binary):
    weird = 'we"ird\\dir'
    result = _run(INSTALL, "--skip-checksum", str(binary), weird, cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    command = _printed_config(result.stdout)["mcpServers"]["play-store"]["command"]
    assert command == str((tmp_path / weird / "play-store-mcp").resolve())


def test_install_rejects_control_characters_in_path(tmp_path, binary):
    result = _run(INSTALL, "--skip-checksum", str(binary), "bad\ndir", cwd=tmp_path)
    assert result.returncode == 2
    assert not (tmp_path / "bad\ndir").exists()


def test_install_rejects_unknown_option(tmp_path, binary):
    result = _run(INSTALL, "--force", str(binary), cwd=tmp_path)
    assert result.returncode == 2


# ------------------------------------------------------------------ build.sh


def test_build_refuses_non_macos_before_doing_anything(tmp_path):
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    marker = tmp_path / "uv-ran"
    (fake_bin / "uname").write_text("#!/bin/sh\necho Linux\n")
    (fake_bin / "uv").write_text(f"#!/bin/sh\ntouch '{marker}'\n")
    for tool in fake_bin.iterdir():
        tool.chmod(0o755)
    env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}"}
    result = _run(BUILD, str(tmp_path / "out"), cwd=tmp_path, env=env)
    assert result.returncode == 2
    assert "macOS only" in result.stderr
    assert not marker.exists()
    assert not (tmp_path / "out").exists()


def test_build_pins_lockfile_and_stages_before_publishing():
    text = BUILD.read_text()
    assert "uv sync --locked --inexact --extra build" in text
    # PyInstaller writes into the temp dir; only the smoke-tested file is moved out.
    assert '--distpath "$WORK/dist"' in text
    smoke = text.index("smoke.py")
    assert smoke < text.index('mv -f "$BUILT" "$BIN"')
    assert smoke < text.index("$BIN.sha256")


# ------------------------------------------------------------------ smoke.py


def _load_smoke():
    spec = importlib.util.spec_from_file_location("macos_smoke", PACKAGING / "smoke.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_smoke_env_has_no_credentials_and_isolated_home(tmp_path):
    smoke = _load_smoke()
    env = smoke._env("0", str(tmp_path))
    assert not any(key.startswith("GOOGLE") for key in env)
    assert env["HOME"] == str(tmp_path)
    assert env["CLOUDSDK_CONFIG"].startswith(str(tmp_path))
    assert env["PLAY_STORE_MCP_READ_ONLY"] == "1"


def test_smoke_rejects_non_executable(tmp_path):
    smoke = _load_smoke()
    errors = smoke.run(str(tmp_path / "missing"))
    assert errors and "not an executable" in errors[0]


def test_smoke_fails_fast_on_a_binary_that_is_not_a_server(tmp_path):
    smoke = _load_smoke()
    fake = tmp_path / "fake"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    errors = smoke.run(str(fake), total_timeout=20)
    assert errors


def test_smoke_times_out_on_a_hanging_binary(tmp_path):
    smoke = _load_smoke()
    fake = tmp_path / "hang"
    fake.write_text("#!/bin/sh\nexec sleep 30\n")
    fake.chmod(0o755)
    errors = smoke.run(str(fake), total_timeout=2)
    assert errors


SERVER_SCRIPT = Path(sys.executable).parent / "play-store-mcp"


@pytest.mark.skipif(not SERVER_SCRIPT.exists(), reason="console script not installed")
def test_smoke_passes_against_the_real_server():
    smoke = _load_smoke()
    assert smoke.run(str(SERVER_SCRIPT)) == []
