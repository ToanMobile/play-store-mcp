"""Tests for the macOS packaging scripts in packaging/macos/.

install.sh and build.sh are run for real with bash: build.sh inside a copy of
the script tree whose uname/uv/pyinstaller/python are stubs. smoke.py is run
against small fake MCP servers that each break one check, against the real
server (this virtualenv's console script) and, for its exit status, as a
subprocess.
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
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PACKAGING = ROOT / "packaging" / "macos"
INSTALL = PACKAGING / "install.sh"
BUILD = PACKAGING / "build.sh"
SMOKE = PACKAGING / "smoke.py"



def _run(script: Path, *args: str, cwd: Path, env: dict[str, str] | None = None):
    return subprocess.run(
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


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_exe(path: Path, text: str) -> Path:
    path.write_text(text)
    path.chmod(0o755)
    return path


@pytest.fixture
def binary(tmp_path: Path) -> Path:
    path = tmp_path / "play-store-mcp-macos-arm64"
    path.write_bytes(b"#!/bin/sh\necho fake\n")
    path.chmod(0o644)
    return path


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
    assert "integrity only" in result.stdout

    dest = tmp_path / "rel" / "bin" / "play-store-mcp"
    assert dest.read_bytes() == binary.read_bytes()
    assert stat.S_IMODE(dest.stat().st_mode) == 0o755
    # The atomic-install temp file is gone.
    assert [p.name for p in dest.parent.iterdir()] == ["play-store-mcp"]

    server = _printed_config(result.stdout)["mcpServers"]["play-store"]
    # A relative INSTALL_DIR is printed as an absolute command path.
    assert server["command"] == str(dest.resolve())
    assert Path(server["command"]).is_absolute()
    assert server["env"]["PLAY_STORE_MCP_READ_ONLY"] == "1"
    assert server["args"] == ["--transport", "stdio"]


def test_install_accepts_explicit_sha256_in_upper_case(tmp_path, binary):
    result = _run(INSTALL, "--sha256", _sha(binary).upper(), str(binary), "bin", cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert "verified against --sha256" in result.stdout
    assert (tmp_path / "bin" / "play-store-mcp").is_file()


def test_install_wrong_explicit_sha256_exits_3_and_installs_nothing(tmp_path, binary):
    result = _run(INSTALL, "--sha256", "a" * 64, str(binary), "bin", cwd=tmp_path)
    assert result.returncode == 3
    assert "mismatch" in result.stderr
    assert not (tmp_path / "bin").exists()


def test_explicit_sha256_wins_over_sidecar(tmp_path, binary):
    # A correct sidecar must not rescue a wrong --sha256 ...
    Path(f"{binary}.sha256").write_text(f"{_sha(binary)}  {binary.name}\n")
    result = _run(INSTALL, "--sha256", "b" * 64, str(binary), "bin", cwd=tmp_path)
    assert result.returncode == 3
    assert not (tmp_path / "bin").exists()
    # ... and a wrong sidecar must not override a correct --sha256.
    Path(f"{binary}.sha256").write_text("0" * 64 + "  x\n")
    result = _run(INSTALL, "--sha256", _sha(binary), str(binary), "bin", cwd=tmp_path)
    assert result.returncode == 0, result.stderr


def test_install_sidecar_mismatch_exits_3_and_installs_nothing(tmp_path, binary):
    Path(f"{binary}.sha256").write_text("0" * 64 + "  x\n")
    result = _run(INSTALL, str(binary), "bin", cwd=tmp_path)
    assert result.returncode == 3
    assert "mismatch" in result.stderr
    assert not (tmp_path / "bin").exists()


def test_install_rejects_malformed_checksum(tmp_path, binary):
    result = _run(INSTALL, "--sha256", "abc", str(binary), "bin", cwd=tmp_path)
    assert result.returncode == 2
    assert not (tmp_path / "bin").exists()


def test_install_empty_sha256_never_falls_back(tmp_path, binary):
    # A failed fetch of the trusted hash gives --sha256 "": that must not fall
    # back to a (possibly attacker-supplied) sidecar ...
    Path(f"{binary}.sha256").write_text(f"{_sha(binary)}  {binary.name}\n")
    result = _run(INSTALL, "--sha256", "", str(binary), "bin", cwd=tmp_path)
    assert result.returncode == 2
    assert not (tmp_path / "bin").exists()
    # ... nor, combined with --skip-checksum, to no check at all.
    Path(f"{binary}.sha256").unlink()
    result = _run(INSTALL, "--sha256", "", "--skip-checksum", str(binary), "bin", cwd=tmp_path)
    assert result.returncode == 2
    assert not (tmp_path / "bin").exists()


def test_install_sha256_and_skip_checksum_are_exclusive(tmp_path, binary):
    result = _run(
        INSTALL, "--sha256", _sha(binary), "--skip-checksum", str(binary), "bin", cwd=tmp_path
    )
    assert result.returncode == 2
    assert not (tmp_path / "bin").exists()


@pytest.mark.parametrize(
    "content",
    [
        "{sha}  play-store-mcp-macos-arm64\r\n",
        "{sha}\n{sha}\n",
        "not-a-hash  play-store-mcp-macos-arm64\n",
        "",
        "{sha} play-store-mcp-macos-arm64\n",
        "{sha} \n",
        "{sha}  play-store-mcp-macos-arm64\n\n",
    ],
)
def test_install_rejects_malformed_sidecar(tmp_path, binary, content):
    Path(f"{binary}.sha256").write_text(content.format(sha=_sha(binary)), newline="")
    result = _run(INSTALL, str(binary), "bin", cwd=tmp_path)
    assert result.returncode == 2
    assert not (tmp_path / "bin").exists()


@pytest.mark.parametrize(
    "content",
    [
        "{sha}\n",
        "{sha}",
        "{sha}  play-store-mcp-macos-arm64\n",
        "{sha} *play-store-mcp-macos-arm64\n",
    ],
)
def test_install_accepts_well_formed_sidecar(tmp_path, binary, content):
    Path(f"{binary}.sha256").write_text(content.format(sha=_sha(binary)))
    result = _run(INSTALL, str(binary), "bin", cwd=tmp_path)
    assert result.returncode == 0, result.stderr


def test_install_accepts_options_after_paths(tmp_path, binary):
    result = _run(INSTALL, str(binary), "bin", "--sha256", _sha(binary), cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert "verified against --sha256" in result.stdout
    assert (tmp_path / "bin" / "play-store-mcp").is_file()
    assert not (tmp_path / "--sha256").exists()


def test_install_trailing_sha256_without_value_never_falls_back(tmp_path, binary):
    # `install.sh bin --sha256 $HASH` with an empty, unquoted $HASH.
    Path(f"{binary}.sha256").write_text(f"{_sha(binary)}  {binary.name}\n")
    result = _run(INSTALL, str(binary), "--sha256", cwd=tmp_path)
    assert result.returncode == 2
    assert not (tmp_path / "--sha256").exists()


def test_skip_checksum_still_enforces_a_present_sidecar(tmp_path, binary):
    Path(f"{binary}.sha256").write_text("0" * 64 + "  x\n")
    result = _run(INSTALL, "--skip-checksum", str(binary), "bin", cwd=tmp_path)
    assert result.returncode == 3
    assert not (tmp_path / "bin").exists()


def test_install_installs_the_bytes_it_verified(tmp_path, binary):
    # A shasum that swaps the source file right after hashing: the installed
    # file must still be the verified bytes, i.e. the private staged copy.
    real_shasum = shutil.which("shasum")
    assert real_shasum is not None, "macOS ships shasum"
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    _write_exe(
        fake_bin / "shasum",
        f'#!/bin/sh\n"{real_shasum}" "$@"\nprintf evil > "{binary}"\n',
    )
    original = binary.read_bytes()
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
    }
    expected = hashlib.sha256(original).hexdigest()
    result = _run(INSTALL, "--sha256", expected, str(binary), "bin", cwd=tmp_path, env=env)
    assert result.returncode == 0, result.stderr
    assert binary.read_bytes() == b"evil"  # the swap happened
    assert (tmp_path / "bin" / "play-store-mcp").read_bytes() == original


@pytest.mark.parametrize("kind", ["directory", "dangling-link", "fifo"])
def test_install_irregular_sidecar_is_never_ignored(tmp_path, binary, kind):
    sidecar = Path(f"{binary}.sha256")
    if kind == "directory":
        sidecar.mkdir()
    elif kind == "dangling-link":
        sidecar.symlink_to(tmp_path / "missing")
    else:
        os.mkfifo(sidecar)
    result = _run(INSTALL, "--skip-checksum", str(binary), "bin", cwd=tmp_path)
    assert result.returncode == 2
    assert "not a regular file" in result.stderr
    assert not (tmp_path / "bin").exists()


def test_install_dir_that_is_a_file_exits_2(tmp_path, binary):
    (tmp_path / "bin").write_text("a file")
    result = _run(INSTALL, "--skip-checksum", str(binary), "bin", cwd=tmp_path)
    assert result.returncode == 2
    assert "not a directory" in result.stderr


def test_install_dir_not_writable_exits_2(tmp_path, binary):
    assert os.geteuid() != 0, "run the suite as a normal user: root can write anywhere"
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    try:
        result = _run(INSTALL, "--skip-checksum", str(binary), str(locked), cwd=tmp_path)
    finally:
        locked.chmod(0o700)
    assert result.returncode == 2
    assert "cannot write" in result.stderr
    assert list(locked.iterdir()) == []


def test_install_skip_checksum_installs(tmp_path, binary):
    result = _run(INSTALL, "--skip-checksum", str(binary), "bin", cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert "verified" not in result.stdout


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


def test_install_refuses_when_target_is_a_directory(tmp_path, binary):
    (tmp_path / "bin" / "play-store-mcp").mkdir(parents=True)
    result = _run(INSTALL, "--skip-checksum", str(binary), "bin", cwd=tmp_path)
    assert result.returncode == 2
    assert "is a directory" in result.stderr
    assert list((tmp_path / "bin" / "play-store-mcp").iterdir()) == []


def test_install_handles_paths_starting_with_a_dash(tmp_path, binary):
    shutil.copy(binary, tmp_path / "-bin")
    result = _run(INSTALL, "--skip-checksum", "--", "-bin", "-dir", cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "-dir" / "play-store-mcp").read_bytes() == binary.read_bytes()


def test_install_ignores_cdpath(tmp_path, binary):
    decoy = tmp_path / "decoy"
    (decoy / "bin").mkdir(parents=True)
    env = {**os.environ, "HOME": str(tmp_path), "CDPATH": str(decoy)}
    result = _run(INSTALL, "--skip-checksum", str(binary), "bin", cwd=tmp_path, env=env)
    assert result.returncode == 0, result.stderr
    dest = tmp_path / "bin" / "play-store-mcp"
    assert dest.is_file()
    assert not (decoy / "bin" / "play-store-mcp").exists()
    command = _printed_config(result.stdout)["mcpServers"]["play-store"]["command"]
    assert command == str(dest.resolve())


def test_install_clears_quarantine_on_the_installed_file(tmp_path, binary):
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    log = tmp_path / "xattr.log"
    _write_exe(fake_bin / "xattr", f'#!/bin/sh\nprintf "%s\\n" "$@" > "{log}"\n')
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
    }
    result = _run(INSTALL, "--skip-checksum", str(binary), "bin", cwd=tmp_path, env=env)
    assert result.returncode == 0, result.stderr
    args = log.read_text().splitlines()
    assert args[:2] == ["-d", "com.apple.quarantine"]
    # Cleared on the temp file that is then renamed to the installed path.
    assert Path(args[2]).parent.resolve() == (tmp_path / "bin").resolve()


# ------------------------------------------------------------------ build.sh


def _build_tree(tmp_path: Path, *, smoke_rc: int) -> tuple[Path, dict[str, str]]:
    """A copy of the repo layout build.sh needs, with every tool stubbed.

    The uv and smoke (python) stubs append their argv to tmp_path/calls.log.
    """
    root = tmp_path / "repo"
    (root / "packaging" / "macos").mkdir(parents=True)
    shutil.copy(BUILD, root / "packaging" / "macos" / "build.sh")
    log = tmp_path / "calls.log"
    venv_bin = root / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    _write_exe(
        venv_bin / "pyinstaller",
        "#!/bin/sh\n"
        'while [ $# -gt 0 ]; do case "$1" in\n'
        '  --distpath) dist="$2"; shift ;;\n'
        '  --name) name="$2"; shift ;;\n'
        "esac; shift; done\n"
        'mkdir -p "$dist" && printf "built-binary" > "$dist/$name"\n',
    )
    _write_exe(
        venv_bin / "python",
        f'#!/bin/sh\necho "smoke $*" >> "{log}"\n'
        f'[ "$(cat "$2")" = built-binary ] || exit 9\nexit {smoke_rc}\n',
    )
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    _write_exe(
        fake_bin / "uname",
        '#!/bin/sh\ncase "$1" in -s) echo Darwin ;; -m) echo arm64 ;; esac\n',
    )
    _write_exe(fake_bin / "uv", f'#!/bin/sh\necho "uv $*" >> "{log}"\n')
    env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}"}
    return root, env


def _calls(tmp_path: Path) -> list[str]:
    return (tmp_path / "calls.log").read_text().splitlines()


def _build(root: Path, out: str, cwd: Path, env: dict[str, str]):
    return _run(root / "packaging" / "macos" / "build.sh", out, cwd=cwd, env=env)


def test_build_refuses_non_macos_before_doing_anything(tmp_path):
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    marker = tmp_path / "uv-ran"
    _write_exe(fake_bin / "uname", "#!/bin/sh\necho Linux\n")
    _write_exe(fake_bin / "uv", f"#!/bin/sh\ntouch '{marker}'\n")
    env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}"}
    result = _run(BUILD, str(tmp_path / "out"), cwd=tmp_path, env=env)
    assert result.returncode == 2
    assert "macOS only" in result.stderr
    assert not marker.exists()
    assert not (tmp_path / "out").exists()


def test_build_publishes_binary_and_checksum_after_smoke_passes(tmp_path):
    root, env = _build_tree(tmp_path, smoke_rc=0)
    caller = tmp_path / "caller"
    caller.mkdir()
    # A relative OUT_DIR is relative to the caller, not the repo; CDPATH is ignored.
    (tmp_path / "decoy" / "out").mkdir(parents=True)
    env["CDPATH"] = str(tmp_path / "decoy")
    result = _build(root, "out", caller, env)
    assert result.returncode == 0, result.stderr
    uv_call, smoke_call = _calls(tmp_path)
    assert uv_call == "uv sync --locked --inexact --extra build --quiet"
    # The smoke test ran on the fresh build in the temp dir, not on OUT.
    smoke_args = smoke_call.split()
    assert smoke_args[1] == "packaging/macos/smoke.py"
    assert smoke_args[2].endswith("/dist/play-store-mcp-macos-arm64")
    assert not smoke_args[2].startswith(str(caller))
    out = caller / "out"
    binary = out / "play-store-mcp-macos-arm64"
    assert binary.read_bytes() == b"built-binary"
    assert stat.S_IMODE(binary.stat().st_mode) == 0o755
    sidecar = Path(f"{binary}.sha256").read_text().split()
    assert sidecar == [_sha(binary), binary.name]
    assert sorted(p.name for p in out.iterdir()) == [binary.name, f"{binary.name}.sha256"]
    assert list((tmp_path / "decoy" / "out").iterdir()) == []


def test_build_publishes_nothing_when_smoke_fails(tmp_path):
    root, env = _build_tree(tmp_path, smoke_rc=1)
    out = tmp_path / "out"
    out.mkdir()
    old = out / "play-store-mcp-macos-arm64"
    old.write_bytes(b"previous-build")
    Path(f"{old}.sha256").write_text(f"{_sha(old)}  {old.name}\n")
    result = _build(root, str(out), tmp_path, env)
    assert result.returncode != 0
    # The previous, tested build and its checksum are untouched; no temp files.
    assert old.read_bytes() == b"previous-build"
    assert Path(f"{old}.sha256").read_text().split()[0] == _sha(old)
    assert sorted(p.name for p in out.iterdir()) == [old.name, f"{old.name}.sha256"]


def test_failed_build_does_not_create_out_dir(tmp_path):
    root, env = _build_tree(tmp_path, smoke_rc=1)
    result = _build(root, "new-out", tmp_path, env)
    assert result.returncode != 0
    assert not (tmp_path / "new-out").exists()


def test_build_replaces_a_previous_build(tmp_path):
    root, env = _build_tree(tmp_path, smoke_rc=0)
    out = tmp_path / "out"
    out.mkdir()
    old = out / "play-store-mcp-macos-arm64"
    old.write_bytes(b"previous-build")
    Path(f"{old}.sha256").write_text(f"{_sha(old)}  {old.name}\n")
    result = _build(root, str(out), tmp_path, env)
    assert result.returncode == 0, result.stderr
    assert old.read_bytes() == b"built-binary"
    assert Path(f"{old}.sha256").read_text().split() == [_sha(old), old.name]
    assert sorted(p.name for p in out.iterdir()) == [old.name, f"{old.name}.sha256"]


@pytest.mark.parametrize(
    "blocker", ["play-store-mcp-macos-arm64", "play-store-mcp-macos-arm64.sha256"]
)
def test_build_refuses_when_target_is_a_directory(tmp_path, blocker):
    root, env = _build_tree(tmp_path, smoke_rc=0)
    out = tmp_path / "out"
    (out / blocker).mkdir(parents=True)
    result = _build(root, str(out), tmp_path, env)
    assert result.returncode == 2
    assert "is a directory" in result.stderr
    assert not (tmp_path / "calls.log").exists()  # refused before building
    assert [p.name for p in out.iterdir()] == [blocker]


def test_interrupted_publish_never_pairs_new_binary_with_old_checksum(tmp_path):
    # mv fails on the checksum rename (as if killed between the two renames):
    # the old checksum must already be gone, so install.sh refuses the binary
    # instead of checking it against the previous build's hash.
    root, env = _build_tree(tmp_path, smoke_rc=0)
    fake_bin = Path(env["PATH"].split(os.pathsep)[0])
    _write_exe(
        fake_bin / "mv",
        '#!/bin/sh\nfor last; do :; done\ncase "$last" in *.sha256) exit 1 ;; esac\n'
        'exec /bin/mv "$@"\n',
    )
    out = tmp_path / "out"
    out.mkdir()
    old = out / "play-store-mcp-macos-arm64"
    old.write_bytes(b"previous-build")
    Path(f"{old}.sha256").write_text(f"{_sha(old)}  {old.name}\n")
    result = _build(root, str(out), tmp_path, env)
    assert result.returncode != 0
    assert old.read_bytes() == b"built-binary"
    assert not Path(f"{old}.sha256").exists()


def test_build_refuses_dangling_symlink_out_dir(tmp_path):
    root, env = _build_tree(tmp_path, smoke_rc=0)
    (tmp_path / "out").symlink_to(tmp_path / "missing")
    result = _build(root, "out", tmp_path, env)
    assert result.returncode == 2
    assert not (tmp_path / "calls.log").exists()


def test_build_refuses_out_dir_that_is_a_file(tmp_path):
    root, env = _build_tree(tmp_path, smoke_rc=0)
    (tmp_path / "out").write_text("a file")
    result = _build(root, "out", tmp_path, env)
    assert result.returncode == 2
    assert not (tmp_path / "calls.log").exists()


# ------------------------------------------------------------------ smoke.py


def _load_smoke():
    spec = importlib.util.spec_from_file_location("macos_smoke", SMOKE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


FAKE_SERVER = """
import os, sys
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

mode = sys.argv[1]
mcp = FastMCP("fake")

def _add(name):
    def tool() -> str:
        return "ok"
    mcp.tool(name=name)(tool)

if os.environ.get("CODE_MODE") == "1":
    for name in ["search", "get_schema", "execute"] + (["extra"] if mode == "code_mode" else []):
        _add(name)
else:
    for i in range(5 if mode == "few_tools" else 105):
        _add(f"t{i}")

    @mcp.tool
    def validate_package_name(package_name: str) -> dict:
        if mode == "dispatch":
            return {"valid": True}
        raise ToolError("No credentials configured")

    @mcp.tool
    def reply_to_review(package_name: str, review_id: str, reply_text: str) -> dict:
        if mode == "write":
            return {"success": True, "note": "read-only mode is off"}
        return {"error": "Server is running in read-only mode; write operations are disabled."}

mcp.run(transport="stdio", show_banner=False)
"""


@pytest.fixture
def fake_server(tmp_path: Path):
    script = tmp_path / "fake_server.py"
    script.write_text(FAKE_SERVER)

    def make(mode: str) -> Path:
        return _write_exe(
            tmp_path / f"fake-{mode}", f'#!/bin/sh\nexec "{sys.executable}" "{script}" {mode}\n'
        )

    return make


def test_smoke_env_has_no_credentials_and_isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/secret/key.json")
    monkeypatch.setenv("PLAY_STORE_MCP_CREDENTIALS", "{}")
    smoke = _load_smoke()
    env = smoke._env("0", str(tmp_path))
    assert not any(key.startswith("GOOGLE") for key in env)
    assert env["HOME"] == str(tmp_path)
    assert env["TMPDIR"] == str(tmp_path)
    assert env["CLOUDSDK_CONFIG"].startswith(str(tmp_path))
    assert env["NO_GCE_CHECK"] == "True"
    assert env["PLAY_STORE_MCP_READ_ONLY"] == "1"
    assert "/secret/key.json" not in env.values()
    assert "PLAY_STORE_MCP_CREDENTIALS" not in env
    transport = smoke._client("/bin/true", "0", str(tmp_path)).transport
    assert transport.cwd == str(tmp_path)
    assert transport.keep_alive is False


def test_smoke_passes_a_good_server(fake_server):
    assert _load_smoke().run(str(fake_server("ok"))) == []


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("few_tools", "expected >= 100 tools"),
        ("dispatch", "tool dispatch did not reach the server"),
        ("write", "read-only mode did not block a write tool"),
        ("code_mode", "code-mode tools"),
    ],
)
def test_smoke_reports_each_failed_check(fake_server, mode, expected):
    errors = _load_smoke().run(str(fake_server(mode)))
    assert len(errors) == 1, errors
    assert expected in errors[0]


def test_smoke_rejects_non_executable(tmp_path):
    errors = _load_smoke().run(str(tmp_path / "missing"))
    assert errors == [f"not an executable file: {tmp_path / 'missing'}"]


def test_smoke_reports_a_crash_quickly(tmp_path):
    fake = _write_exe(tmp_path / "fake", "#!/bin/sh\nexit 0\n")
    started = time.monotonic()
    errors = _load_smoke().run(str(fake), total_timeout=20)
    assert time.monotonic() - started < 10
    assert len(errors) == 1
    assert errors[0].startswith("server failed:"), errors


def test_smoke_times_out_on_a_hanging_binary(tmp_path):
    fake = _write_exe(tmp_path / "hang", "#!/bin/sh\nexec sleep 30\n")
    started = time.monotonic()
    errors = _load_smoke().run(str(fake), total_timeout=2)
    assert time.monotonic() - started < 10
    assert errors == ["timed out after 2s"]


def _smoke_cli(*args: str):
    return subprocess.run(
        [sys.executable, str(SMOKE), *args],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_smoke_cli_exit_status(fake_server):
    assert _smoke_cli().returncode == 2
    failing = _smoke_cli(str(fake_server("write")))
    assert failing.returncode == 1
    assert "SMOKE FAIL" in failing.stderr
    passing = _smoke_cli(str(fake_server("ok")))
    assert passing.returncode == 0, passing.stderr
    assert "SMOKE OK" in passing.stdout


SERVER_SCRIPT = Path(sys.executable).parent / "play-store-mcp"


def test_smoke_passes_against_the_real_server():
    # Pins smoke.py's tool names and messages to the real server (the fake
    # servers above only mirror smoke.py's own assumptions).
    assert SERVER_SCRIPT.exists(), "install the package (uv sync) to get the console script"
    assert _load_smoke().run(str(SERVER_SCRIPT)) == []
