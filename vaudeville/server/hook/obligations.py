"""Process-local verification obligations for native Claude Code and Codex hooks."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock

from vaudeville.rules.cache import project_root_for
from vaudeville.server.harness import HookEvent
from vaudeville.server.user_config import PrototypeVerificationConfig
from vaudeville.verify import invocation, passed_receipt

_MAX_SCOPES = 256
_MAX_HISTORY = 512
_PATCH_RESULT = "\nOutput:\nSuccess. Updated the following files:\n"
_Id = tuple[str, str]


def _edited(event: HookEvent, root: Path) -> bool:
    inputs = event.tool_input or {}
    response = event.raw.get("tool_response")
    if event.harness == "claude-code" and event.tool_name in {"Edit", "Write"}:
        path = inputs.get("file_path")
        return (
            isinstance(path, str)
            and Path(path).is_absolute()
            and (
                not isinstance(response, Mapping)
                or ("error" not in response and response.get("success") is not False)
            )
            and Path(path).resolve().is_relative_to(root)
        )
    patch = inputs.get("command")
    if (
        event.harness != "codex"
        or event.raw.get("tool_name") != "apply_patch"
        or not isinstance(response, str)
        or not response.startswith("Exit code: 0\n")
        or not isinstance(patch, str)
        or "*** Begin Patch" not in patch.splitlines()
    ):
        return False
    reported = response.partition(_PATCH_RESULT)[2]
    paths = [
        line[2:]
        for line in reported.splitlines()
        if line.startswith(("A ", "M ", "D ")) and line[2:]
    ]
    if not paths:
        return False
    # A move changes two paths, but Codex lists only the destination in its success report.
    lines = patch.splitlines()
    paths.extend(
        source.removeprefix("*** Update File: ")
        for source, dest in zip(lines, lines[1:], strict=False)
        if source.startswith("*** Update File: ") and dest.startswith("*** Move to: ")
    )
    return any((Path(event.cwd) / path).resolve().is_relative_to(root) for path in paths)


def _confirmed(event: HookEvent, command: str, cwd: Path, *, wrapped: bool) -> bool:
    response = event.raw.get("tool_response")
    if event.harness == "codex":
        return (
            wrapped
            and isinstance(response, str)
            and response.rstrip("\r\n") == passed_receipt(command, cwd)
        )
    if not isinstance(response, Mapping):
        return False
    stdout = response.get("stdout")
    if (
        not isinstance(stdout, str)
        or not isinstance(response.get("stderr"), str)
        or response.get("interrupted") is not False
        or response.get("success") is False
        or "error" in response
        or response.get("backgroundTaskId")
        or any(
            response.get(flag) is True
            for flag in (
                "background",
                "run_in_background",
                "backgroundedByUser",
                "backgroundedByAssistant",
                "backgroundedByAuto",
            )
        )
    ):
        return False
    if "exit_code" in response:
        code = response["exit_code"]
        if type(code) is not int or code != 0:
            return False
        if not wrapped:
            return True
    return wrapped and stdout.rstrip("\r\n") == passed_receipt(command, cwd)


@dataclass
class _Scope:
    generation: int = 0
    cleared: int = 0
    attempts: OrderedDict[_Id, tuple[int, str, Path]] = field(default_factory=OrderedDict)
    completed: OrderedDict[_Id, None] = field(default_factory=OrderedDict)

    def remember(self, identity: _Id) -> bool:
        if identity in self.completed:
            return False
        self.completed[identity] = None
        if len(self.completed) > _MAX_HISTORY:
            self.completed.popitem(last=False)
        return True

    def interrupt(self) -> None:
        for identity in self.attempts:
            self.remember(identity)
        self.attempts.clear()

    def observe_tool(
        self, event: HookEvent, commands: list[str], root: Path, identity: _Id
    ) -> None:
        if event.event == "PostToolUse" and _edited(event, root):
            if self.remember(identity):
                self.generation += 1
            return
        if event.tool_name != "Bash":
            return
        inputs = event.tool_input or {}
        raw_command = inputs.get("command")
        foreground = (
            event.raw.get("run_in_background") is not True
            and inputs.get("run_in_background") is not True
        )
        cwd = Path(event.cwd).resolve()
        if event.event == "PreToolUse":
            if not foreground or identity in self.attempts or identity in self.completed:
                return
            if any(raw_command in (command, invocation(command)) for command in commands):
                self.attempts[identity] = (self.generation, str(raw_command), cwd)
                if len(self.attempts) > _MAX_HISTORY:
                    self.attempts.popitem(last=False)
        elif event.event in {"PostToolUse", "PostToolUseFailure"}:
            attempt = self.attempts.pop(identity, None)
            if not self.remember(identity) or not foreground or event.event != "PostToolUse":
                return
            if attempt != (self.generation, raw_command, cwd):
                return
            for command in commands:
                wrapped = raw_command == invocation(command)
                if (wrapped or raw_command == command) and _confirmed(
                    event, command, cwd, wrapped=wrapped
                ):
                    self.cleared = self.generation
                    return


class ObligationTracker:
    """Observe hooks in received order under a short state lock."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._scopes: OrderedDict[tuple[str, str, Path], _Scope] = OrderedDict()

    def observe(self, event: HookEvent, config: PrototypeVerificationConfig | None) -> bool:
        """Return whether this Stop has an uncleared edit obligation."""
        session = event.raw.get("session_id")
        if (
            event.harness not in {"claude-code", "codex"}
            or not isinstance(session, str)
            or not session
            or "agent_id" in event.raw
        ):
            return False
        scope = (event.harness, session)
        with self._lock:
            if event.event in {"SessionEnd", "Interrupt"}:
                for key in tuple(self._scopes):
                    if key[:2] == scope:
                        if event.event == "SessionEnd":
                            del self._scopes[key]
                        else:
                            self._scopes[key].interrupt()
                return False
            if config is None or not event.cwd:
                return False
            root = Path(project_root_for(event.cwd)).resolve()
            key = (*scope, root)
            state = self._scopes.get(key)
            if state is None:
                state = _Scope()
                self._scopes[key] = state
                if len(self._scopes) > _MAX_SCOPES:
                    self._scopes.popitem(last=False)
            self._scopes.move_to_end(key)
            tool_id = event.raw.get("tool_use_id")
            turn = event.raw.get("turn_id") if event.harness == "codex" else ""
            if isinstance(tool_id, str) and tool_id and isinstance(turn, str):
                state.observe_tool(event, config.commands, root, (turn, tool_id))
            return event.event == "Stop" and state.generation > state.cleared
