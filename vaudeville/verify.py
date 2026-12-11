"""Run one user-configured check in the calling shell's sandbox, never in the daemon."""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
from pathlib import Path

from vaudeville.server.command_env import child_env
from vaudeville.server.user_config import load_user_config


def invocation(command: str) -> str:
    """Use the installed interpreter, not a module from the project directory."""
    return shlex.join([sys.executable, "-I", "-m", "vaudeville.verify", command])


def passed_receipt(command: str, cwd: Path) -> str:
    return json.dumps(["vaudeville.verify/v1", str(cwd), command, 0])


def main(args: list[str]) -> int:
    user_config = load_user_config()
    config = user_config.prototype_verification
    if len(args) != 1 or config is None or args[0] not in config.commands:
        print("Expected one exact check from prototype_verification.commands.", file=sys.stderr)
        return 2
    command = args[0]
    cwd = Path.cwd()
    # Keep child output separate from proof, including on tools that combine stderr and stdout.
    with subprocess.Popen(
        ["/bin/bash", "-c", command],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=child_env(user_config),
    ) as child:
        assert child.stdout is not None
        tail = b""
        while chunk := child.stdout.read(8192):
            tail = (tail + chunk)[-2048:]
        code = child.wait()
    if code != 0:
        print(
            f"Check failed ({code}): {json.dumps(tail.decode(errors='replace'))}", file=sys.stderr
        )
        return code if code > 0 else 128 - code
    print(passed_receipt(command, cwd))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
