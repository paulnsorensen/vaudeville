"""Tests for hooks/runner.sh — the uv wrapper every command hook runs through.

A fake ``uv`` on PATH tests fallback paths without building a venv.
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import threading

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNNER_SH = os.path.join(PROJECT_ROOT, "hooks", "runner.sh")
BASH = shutil.which("bash") or "/bin/bash"


def _fake_uv(fake_bin: pathlib.Path, body: str) -> None:
    fake_bin.mkdir(exist_ok=True)
    uv = fake_bin / "uv"
    uv.write_text(f"#!{BASH}\n{body}\n")
    uv.chmod(0o755)


def _run(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [BASH, RUNNER_SH, "--harness", "claude-code"],
        env=env,
        input="{}",
        capture_output=True,
        text=True,
        timeout=15,
    )


@pytest.fixture()
def env(tmp_path: pathlib.Path) -> dict[str, str]:
    base = os.environ.copy()
    base["PATH"] = f"{tmp_path / 'bin'}:{base['PATH']}"
    isolated_root = tmp_path / "cold plugin"
    isolated_root.mkdir()
    base["CLAUDE_PLUGIN_ROOT"] = str(isolated_root)
    base.pop("CLAUDE_PLUGIN_DATA", None)
    base.pop("UV_PROJECT_ENVIRONMENT", None)
    return base


def _ready_env(env: dict[str, str], tmp_path: pathlib.Path, harness: str) -> pathlib.Path:
    venv = tmp_path / "plugin data with spaces" / "venv"
    bin_dir = venv / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "python").symlink_to(sys.executable)
    version = f"{sys.version_info.major}.{sys.version_info.minor}.0"
    (venv / "pyvenv.cfg").write_text(f"home = {sys.base_prefix}/bin\nversion_info = {version}\n")
    uv_called = tmp_path / "uv-called"
    _fake_uv(tmp_path / "bin", f"touch '{uv_called}'\nexit 2")
    env.pop("PYTHONPATH", None)
    if harness == "claude-code":
        env["CLAUDE_PLUGIN_ROOT"] = PROJECT_ROOT
        env["CLAUDE_PLUGIN_DATA"] = str(venv.parent)
    else:
        plugin_root = tmp_path / "codex plugin"
        (plugin_root / "hooks").mkdir(parents=True)
        for name in ("runner.sh", "runner.py"):
            (plugin_root / "hooks" / name).symlink_to(pathlib.Path(PROJECT_ROOT) / "hooks" / name)
        (plugin_root / ".venv").symlink_to(venv, target_is_directory=True)
        env.pop("CLAUDE_PLUGIN_ROOT", None)
        env.pop("CLAUDE_PLUGIN_DATA", None)
        env["PLUGIN_ROOT"] = str(plugin_root)
    return uv_called


@pytest.mark.parametrize(
    "case",
    [
        (manifest, harness, exit_code)
        for manifest, harness in (
            ("hooks/hooks.json", "claude-code"),
            (".codex-plugin/hooks.json", "codex"),
        )
        for exit_code in (0, 2, 381)
    ],
)
def test_ready_venv_delivers_manifest_event_once(
    env: dict[str, str],
    tmp_path: pathlib.Path,
    short_sock_path: str,
    case: tuple[str, str, int],
) -> None:
    """Each real manifest command forwards one complete event without uv."""
    manifest_path, harness, daemon_exit = case
    uv_called = _ready_env(env, tmp_path, harness)
    socket_path = os.path.join(short_sock_path, "daemon.sock")
    env["VAUDEVILLE_SOCKET"] = socket_path
    event = {
        "hook_event_name": "Stop",
        "cwd": "/consumer project",
        "session_id": "event with spaces",
        "nested": {"text": "preserve this exact payload"},
    }
    reply = '{"decision":"allow","reason":"daemon receipt"}'
    received: list[dict[str, object]] = []
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(socket_path)
    server.listen(1)

    def serve() -> None:
        with server:
            server.settimeout(3)
            with server.accept()[0] as peer:
                peer.settimeout(3)
                data = peer.makefile("rb").readline()
                received.append(json.loads(data))
                peer.sendall(
                    (json.dumps({"stdout": reply, "exit_code": daemon_exit}) + "\n").encode()
                )
            server.settimeout(0.2)
            try:
                duplicate = server.accept()[0]
            except TimeoutError:
                return
            with duplicate:
                received.append({"duplicate": True})

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    manifest = json.loads((pathlib.Path(PROJECT_ROOT) / manifest_path).read_text())
    command = manifest["hooks"]["Stop"][0]["hooks"][0]["command"]
    result = subprocess.run(
        command,
        shell=True,
        executable=BASH,
        env=env,
        input=json.dumps(event),
        capture_output=True,
        text=True,
        timeout=10,
    )
    thread.join(timeout=4)
    assert not thread.is_alive()
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == reply, result.stderr
    assert received == [
        {"op": "hook", "harness": harness, "event": "Stop", "cwd": event["cwd"], "payload": event}
    ]
    assert not uv_called.exists()


def test_passes_args_and_plugin_data_venv_to_uv(
    env: dict[str, str], tmp_path: pathlib.Path
) -> None:
    seen = tmp_path / "seen.txt"
    _fake_uv(
        tmp_path / "bin",
        f'echo "$UV_PROJECT_ENVIRONMENT" > {seen}\necho "$*" >> {seen}\necho \'{{"ok":1}}\'',
    )
    env["CLAUDE_PLUGIN_DATA"] = str(tmp_path / "data")

    result = _run(env)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == '{"ok":1}'
    venv, args = seen.read_text().splitlines()
    assert venv == str(tmp_path / "data" / "venv")
    root = env["CLAUDE_PLUGIN_ROOT"]
    assert args == (f"run --project {root} python {root}/hooks/runner.py --harness claude-code")


def test_leaves_uv_default_venv_without_plugin_data(
    env: dict[str, str], tmp_path: pathlib.Path
) -> None:
    seen = tmp_path / "seen.txt"
    _fake_uv(tmp_path / "bin", f'echo "${{UV_PROJECT_ENVIRONMENT:-}}" > {seen}')

    result = _run(env)

    assert result.returncode == 0, result.stderr
    assert seen.read_text().strip() == ""


def test_fails_open_when_uv_errors(env: dict[str, str], tmp_path: pathlib.Path) -> None:
    """uv's own exit 2 would read as a Claude Code block; the wrapper allows."""
    _fake_uv(tmp_path / "bin", "echo 'uv: cannot create venv' >&2\nexit 2")

    result = _run(env)

    assert result.returncode == 0


def test_fails_open_when_uv_missing(env: dict[str, str], tmp_path: pathlib.Path) -> None:
    empty_bin = tmp_path / "empty"
    empty_bin.mkdir()
    env["PATH"] = str(empty_bin)

    result = _run(env)

    assert result.returncode == 0
    assert result.stdout == ""


def test_relative_explicit_venv_uses_plugin_root_from_other_cwd(
    env: dict[str, str], tmp_path: pathlib.Path
) -> None:
    root = pathlib.Path(env["CLAUDE_PLUGIN_ROOT"])
    python = root / "custom venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(f"#!{BASH}\necho direct\n")
    python.chmod(0o755)
    uv_called = tmp_path / "uv-called"
    _fake_uv(tmp_path / "bin", f"touch '{uv_called}'\nexit 2")
    env["UV_PROJECT_ENVIRONMENT"] = "custom venv"

    result = subprocess.run(
        [BASH, RUNNER_SH],
        env=env,
        cwd=tmp_path,
        input="{}",
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0
    assert result.stdout.strip() == "direct"
    assert not uv_called.exists()


def test_direct_import_failure_retries_uv_before_reading_stdin(
    env: dict[str, str], tmp_path: pathlib.Path
) -> None:
    root = pathlib.Path(env["CLAUDE_PLUGIN_ROOT"])
    hooks = root / "hooks"
    hooks.mkdir()
    (hooks / "runner.py").symlink_to(pathlib.Path(PROJECT_ROOT) / "hooks" / "runner.py")
    python = root / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    _fake_uv(tmp_path / "bin", "read -r payload\nprintf 'uv:%s\n' \"$payload\"")

    result = _run(env)

    assert result.returncode == 0
    assert result.stdout.strip() == "uv:{}"
    assert "import failed" not in result.stderr


def test_missing_candidate_python_retries_uv_with_stdin(
    env: dict[str, str], tmp_path: pathlib.Path
) -> None:
    root = pathlib.Path(env["CLAUDE_PLUGIN_ROOT"])
    python = root / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.symlink_to(root / "missing")
    _fake_uv(tmp_path / "bin", "read -r payload\nprintf 'uv:%s\n' \"$payload\"")

    result = _run(env)

    assert result.returncode == 0
    assert result.stdout.strip() == "uv:{}"
