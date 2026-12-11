"""Smoke-test the shell hooks on a disposable runner with a fresh per-UID runtime."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import tempfile
import time
from contextlib import suppress
from pathlib import Path

from vaudeville.core.paths import RUNTIME_DIR, is_private_dir

PROJECT = Path(__file__).resolve().parents[1]


def check_daemon(path: Path, payload: dict[str, object]) -> None:
    request = {
        "op": "hook",
        "harness": "claude-code",
        "event": payload["hook_event_name"],
        "cwd": payload["cwd"],
        "payload": payload,
    }
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(10)
        deadline = time.monotonic() + 15
        while True:
            try:
                sock.connect(str(path))
                break
            except (FileNotFoundError, ConnectionRefusedError) as exc:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Daemon did not listen on {path}") from exc
                time.sleep(0.1)
        sock.sendall(json.dumps(request).encode() + b"\n")
        with sock.makefile("rb") as reply:
            response = json.loads(reply.readline())
        if response != {"stdout": "", "exit_code": 0}:
            raise AssertionError(f"Unexpected daemon response: {response!r}")
        print(f"Daemon answered Stop: {response}")


def smoke(home: Path) -> None:
    runtime = home / "run"
    env = {
        "HOME": str(home),
        "PATH": os.environ["PATH"],
        "CLAUDE_PLUGIN_ROOT": str(PROJECT),
        "VAUDEVILLE_RUNTIME_DIR": str(runtime),
        "UV_LOCKED": "1",
        "UV_OFFLINE": "1",
    }
    payload = json.loads((PROJECT / "tests/fixtures/stop-hook-input.json").read_text())
    if payload.get("hook_event_name") != "Stop":
        raise ValueError("Expected a Stop hook fixture")
    payload["cwd"] = str(home)
    with subprocess.Popen(
        ["bash", PROJECT / "hooks/session-start.sh"],
        cwd=home,
        env=env,
        stdin=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as startup:
        try:
            event = {"hook_event_name": "SessionStart", "source": "startup", "cwd": str(home)}
            startup.communicate(json.dumps(event), timeout=30)
            if startup.returncode != 0:
                raise RuntimeError(f"SessionStart exited with {startup.returncode}")
            check_daemon(runtime / "vaudeville.sock", payload)
            missing = home / "missing.sock"
            result = subprocess.run(
                ["bash", PROJECT / "hooks/runner.sh", "--harness", "claude-code"],
                input=json.dumps(payload),
                cwd=home,
                env={**env, "VAUDEVILLE_SOCKET": str(missing)},
                text=True,
                capture_output=True,
                check=True,
                timeout=15,
            )
            if result.stdout.strip() or str(missing) not in result.stderr:
                raise AssertionError(
                    f"Unexpected hook output: {result.stdout!r}, {result.stderr!r}"
                )
            print("Runner allowed Stop with no hook output at the missing socket.")
        finally:
            # The hook backgrounds uv. Its isolated process group includes the daemon.
            with suppress(ProcessLookupError):
                os.killpg(startup.pid, signal.SIGTERM)
                startup.wait(timeout=5)
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    os.killpg(startup.pid, 0)
                    time.sleep(0.05)
                os.killpg(startup.pid, signal.SIGKILL)
                raise RuntimeError("The test daemon did not stop on SIGTERM")


if __name__ == "__main__":
    # The server keeps its version stamp here even with VAUDEVILLE_RUNTIME_DIR set.
    if not is_private_dir(RUNTIME_DIR) or any(Path(RUNTIME_DIR).iterdir()):
        raise SystemExit(f"Reserve an empty, private {RUNTIME_DIR} on a disposable runner first.")
    with tempfile.TemporaryDirectory(prefix="vd-", dir="/tmp") as directory:
        smoke(Path(directory))
