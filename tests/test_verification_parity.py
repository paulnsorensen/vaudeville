"""Check native edit receipts and terminal evidence at the hook entry point."""

from __future__ import annotations

import json
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from vaudeville.server.hook import obligations, pipeline
from vaudeville.server.hook.obligations import ObligationTracker
from vaudeville.server.user_config import UserConfig
from vaudeville.verify import invocation, passed_receipt

PATCH = "*** Begin Patch\n*** Add File: probe.txt\n+fixture line\n*** End Patch"
PATCH_OK = (
    "Exit code: 0\nWall time: 0 seconds\nOutput:\n"
    "Success. Updated the following files:\nA probe.txt\n"
)
CHECK = "grep -q present probe.txt"


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(pipeline, "_obligations", ObligationTracker())
    (tmp_path / ".git").mkdir()


@dataclass
class Host:
    root: Path
    harness: str
    config: UserConfig | None = None

    def send(
        self, event: str, tool: str = "", identity: str = "", **fields: object
    ) -> dict[str, object]:
        payload = {
            "hook_event_name": event,
            "cwd": str(self.root),
            "session_id": "same-session",
            "turn_id": "turn",
            "tool_name": tool,
            "tool_use_id": identity,
            **fields,
        }
        request = {
            "op": "hook",
            "harness": self.harness,
            "event": event,
            "cwd": str(self.root),
            "payload": payload,
        }
        config = self.config or UserConfig.model_validate(
            {"prototype_verification": {"commands": [CHECK], "tier": "block"}}
        )
        result = pipeline.handle_hook_request(request, config=config)
        assert result["exit_code"] == 0
        return json.loads(str(result["stdout"])) if result["stdout"] else {}

    def edit(self, identity: str = "edit") -> None:
        if self.harness == "codex":
            self.send(
                "PostToolUse",
                "apply_patch",
                identity,
                tool_input={"command": PATCH},
                tool_response=PATCH_OK,
            )
        else:
            self.send(
                "PostToolUse",
                "Write",
                identity,
                tool_input={"file_path": str(self.root / "probe.txt")},
                tool_response={"type": "create"},
            )

    def receipt(self, output: str) -> object:
        if self.harness == "codex":
            return output
        return {"stdout": output, "stderr": "", "interrupted": False}


@pytest.mark.parametrize("harness", ["claude-code", "codex"])
def test_native_edit_and_missing_status_keep_reminder(tmp_path: Path, harness: str) -> None:
    host = Host(tmp_path, harness)
    host.edit()
    assert host.send("Stop").get("decision") == "block"
    args = {"command": CHECK}
    host.send("PreToolUse", "Bash", "fail", tool_input=args)
    response = (
        {
            "stdout": "",
            "stderr": "",
            "interrupted": False,
            "returnCodeInterpretation": "No matches found",
        }
        if harness == "claude-code"
        else ""
    )
    host.send("PostToolUse", "Bash", "fail", tool_input=args, tool_response=response)
    assert host.send("Stop").get("decision") == "block"


@pytest.mark.parametrize("harness", ["claude-code", "codex"])
def test_suggested_check_observes_real_exit_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    home = tmp_path / "home"
    (home / ".vaudeville").mkdir(parents=True)
    (home / ".vaudeville" / "config").write_text(
        json.dumps({"prototype_verification": {"commands": [CHECK]}})
    )
    monkeypatch.setenv("HOME", str(home))
    probe = tmp_path / "probe.txt"
    host = Host(tmp_path, harness)
    host.edit()
    # Run the exact command from Stop, not the implementation's receipt generator.
    message = str(host.send("Stop")["reason"])
    cmd = message.split("`")[1]
    for identity, contents, code in [("bad", "absent", 1), ("good", "present", 0)]:
        probe.write_text(contents)
        host.edit("edit-" + identity)
        host.send("PreToolUse", "Bash", identity, tool_input={"command": cmd})
        child = subprocess.run(
            shlex.split(cmd),
            cwd=tmp_path,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
        )
        assert child.returncode == code
        host.send(
            "PostToolUse",
            "Bash",
            identity,
            tool_input={"command": cmd},
            tool_response=host.receipt(child.stdout),
        )
        assert host.send("Stop").get("decision") == ("block" if code else None)
    host.edit("new-edit")
    assert host.send("Stop").get("decision") == "block"


@pytest.mark.parametrize("harness", ["claude-code", "codex"])
def test_receipt_requires_exact_invocation_and_current_edit(tmp_path: Path, harness: str) -> None:
    host = Host(tmp_path, harness)
    host.edit()
    args = {"command": invocation(CHECK)}
    good = host.receipt(passed_receipt(CHECK, tmp_path))
    host.send("PostToolUse", "Bash", "orphan", tool_input=args, tool_response=good)
    host.send("PreToolUse", "Bash", "orphan", tool_input=args)
    host.send("PostToolUse", "Bash", "orphan", tool_input=args, tool_response=good)
    host.send("PreToolUse", "Bash", "stale", tool_input=args)
    host.edit("new-edit")
    host.send("PostToolUse", "Bash", "stale", tool_input=args, tool_response=good)
    for tool_id, command, receipt in [
        ("bare", CHECK, good),
        ("different-dir", invocation(CHECK), host.receipt(passed_receipt(CHECK, tmp_path.parent))),
        ("other-check", invocation(CHECK), host.receipt(passed_receipt("printf yes", tmp_path))),
        (
            "extra-output",
            invocation(CHECK),
            host.receipt("partial\n" + passed_receipt(CHECK, tmp_path)),
        ),
    ]:
        host.send("PreToolUse", "Bash", tool_id, tool_input={"command": command})
        host.send(
            "PostToolUse", "Bash", tool_id, tool_input={"command": command}, tool_response=receipt
        )
    assert host.send("Stop").get("decision") == "block"
    assert "systemMessage" in host.send("Stop", stop_hook_active=True)
    assert host.send("Stop").get("decision") == "block"


@pytest.mark.parametrize(
    ("patch", "response", "pending"),
    [
        (PATCH, PATCH_OK.replace("Exit code: 0", "Exit code: 1"), False),
        (PATCH, "failed", False),
        (PATCH, None, False),
        ("invalid", PATCH_OK, False),
        ("\n" + PATCH + "\n", PATCH_OK, True),
        (PATCH, PATCH_OK.replace("A probe.txt", ""), False),
        (
            "*** Begin Patch\n*** Add File: ../out\n+*** Add File: probe.txt\n*** End Patch",
            PATCH_OK.replace("A probe.txt", "A ../out"),
            False,
        ),
        (
            "*** Begin Patch\n*** Delete File: ../out\n*** Update File: probe.txt\n*** End Patch",
            PATCH_OK.replace("A probe.txt", "D ../out\nM probe.txt"),
            True,
        ),
        (
            "*** Begin Patch\n*** Update File: ../out\n*** Move to: probe.txt\n*** End Patch",
            PATCH_OK.replace("A probe.txt", "M probe.txt"),
            True,
        ),
        (
            "*** Begin Patch\n*** Update File: probe.txt\n*** Move to: ../out\n*** End Patch",
            PATCH_OK.replace("A probe.txt", "M ../out"),
            True,
        ),
        (
            "*** Begin Patch\n*** Delete File: probe.txt\n*** End Patch",
            PATCH_OK.replace("A ", "D "),
            True,
        ),
    ],
)
def test_codex_native_patch_scope(
    tmp_path: Path, patch: str, response: object, pending: bool
) -> None:
    host = Host(tmp_path, "codex")
    host.send(
        "PostToolUse", "apply_patch", "edit", tool_input={"command": patch}, tool_response=response
    )
    assert (host.send("Stop").get("decision") == "block") == pending


def test_config_session_actor_and_turn_isolation(tmp_path: Path) -> None:
    off = Host(tmp_path, "codex", UserConfig())
    off.edit()
    assert off.send("Stop") == {}
    cx = Host(tmp_path, "codex")
    cc = Host(tmp_path, "claude-code")
    assert cx.send("Stop") == {}
    cx.send(
        "PostToolUse",
        "apply_patch",
        "sub",
        agent_id="child",
        tool_input={"command": PATCH},
        tool_response=PATCH_OK,
    )
    assert cx.send("Stop") == {}
    cx.edit()
    assert cc.send("Stop") == {}
    cc.send("SessionEnd")
    args = {"command": invocation(CHECK)}
    cx.send("PreToolUse", "Bash", "run", tool_input=args)
    cx.send(
        "PostToolUse",
        "Bash",
        "run",
        turn_id="other",
        tool_input=args,
        tool_response=passed_receipt(CHECK, tmp_path),
    )
    cx.send(
        "PostToolUse",
        "Bash",
        "run",
        agent_id="child",
        tool_input=args,
        tool_response=passed_receipt(CHECK, tmp_path),
    )
    assert cx.send("Stop").get("decision") == "block"
    cx.send(
        "PostToolUse",
        "Bash",
        "run",
        tool_input=args,
        tool_response=passed_receipt(CHECK, tmp_path),
    )
    assert cx.send("Stop") == {}
    cx.send(
        "PostToolUse",
        "apply_patch",
        "edit",
        turn_id="next",
        tool_input={"command": PATCH},
        tool_response=PATCH_OK,
    )
    assert cx.send("Stop").get("decision") == "block"
    cx.send("SessionEnd")
    assert cx.send("Stop") == {}


def test_incomplete_background_cannot_clear(tmp_path: Path) -> None:
    cc = Host(tmp_path, "claude-code")
    cc.edit()
    args = {"command": invocation(CHECK)}
    cc.send("PreToolUse", "Bash", "pending", tool_input=args)
    cc.send(
        "PostToolUse",
        "Bash",
        "pending",
        tool_input=args,
        tool_response={
            "stdout": passed_receipt(CHECK, tmp_path),
            "stderr": "",
            "interrupted": False,
            "backgroundTaskId": "pending",
        },
    )
    assert cc.send("Stop").get("decision") == "block"


def test_bounded_history_and_scopes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(obligations, "_MAX_SCOPES", 1)
    monkeypatch.setattr(obligations, "_MAX_HISTORY", 1)
    cx = Host(tmp_path, "codex")
    cx.edit("e1")
    cx.edit("e2")
    args = {"command": invocation(CHECK)}
    for ident in ("old", "new"):
        cx.send("PreToolUse", "Bash", ident, tool_input=args)
    cx.send(
        "PostToolUse",
        "Bash",
        "old",
        tool_input=args,
        tool_response=passed_receipt(CHECK, tmp_path),
    )
    assert cx.send("Stop").get("decision") == "block"
    Host(tmp_path, "claude-code").edit()
    assert cx.send("Stop") == {}


def test_interrupt_invalidates_an_in_flight_check(tmp_path: Path) -> None:
    host = Host(tmp_path, "codex")
    host.edit()
    args = {"command": invocation(CHECK)}
    host.send("PreToolUse", "Bash", "running", tool_input=args)
    host.send("Interrupt")
    host.send(
        "PostToolUse",
        "Bash",
        "running",
        tool_input=args,
        tool_response=passed_receipt(CHECK, tmp_path),
    )
    assert host.send("Stop").get("decision") == "block"
