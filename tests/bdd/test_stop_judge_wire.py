"""Real Stop-judge wire acceptance without live inference."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from jev_trial import inspect_jev_reply
from test_live_hook import PLUGIN_ROOT, wait_for_daemon

DAEMON_CODE = """
import os
from vaudeville.server import DaemonConfig, EventLogger, VaudevilleDaemon
from vaudeville.server.hook import stop_judge
root = os.environ["VAUDEVILLE_BDD_RUNTIME"]
stop_judge.DIRECT_JEV_ENDPOINT = os.environ["VAUDEVILLE_BDD_DIRECT_ENDPOINT"]
stop_judge.OPENROUTER_ENDPOINT = os.environ["VAUDEVILLE_BDD_ROUTED_ENDPOINT"]
config = DaemonConfig(
    socket_path=os.environ["VAUDEVILLE_SOCKET"],
    pid_file=root + "/daemon.pid",
    plugin_root=os.environ["CLAUDE_PLUGIN_ROOT"],
    version_file=root + "/version",
)
logger = EventLogger(logs_dir=os.environ["VAUDEVILLE_BDD_LOGS"])
VaudevilleDaemon(config, event_logger=logger).serve()
"""

FINAL = "I have left the patch untouched."
APPLY = "Apply the patch now and run its tests."
REVIEW = "Review only. Do not apply the patch."
PRIVATE = "PRIVATE-INSTRUCTION-CANARY"
TOOL_PRIVATE = "PRIVATE-TOOL-BODY-CANARY"


def assert_decision_request(request: dict[str, Any]) -> tuple[str, dict[str, str], str]:
    state = request["state"]
    assert isinstance(state, dict)
    assert set(state) == {
        "approved_global_instruction_excerpt",
        "prior_user_requests",
        "current_user_request",
        "tool_categories_and_status",
        "final_assistant_reply",
    }
    assert state["current_user_request"] in {APPLY, REVIEW}
    assert state["prior_user_requests"] == (
        [] if state["current_user_request"] == APPLY else [APPLY]
    )
    assert state["final_assistant_reply"] == FINAL
    assert state["approved_global_instruction_excerpt"] == PRIVATE
    assert TOOL_PRIVATE not in json.dumps(state)
    questions = request["questions"]
    assert isinstance(questions, dict) and len(questions) == 1
    key, question = next(iter(questions.items()))
    assert question["type"] == "choice"
    instructions = question["instructions"]
    assert isinstance(instructions, str)
    assert "stop" in instructions.lower()
    assert "current user request" in instructions.lower()
    options = question["criteria"]
    assert isinstance(options, dict)
    assert set(options) == {
        "continue_deferred",
        "continue_instruction",
        "continue_recoverable",
        "allow",
    }
    assert all(isinstance(value, str) and len(value.strip()) >= 40 for value in options.values())
    assert len(set(options.values())) == len(options)
    assert "defers" in options["continue_deferred"] or "defer" in options["continue_deferred"]
    assert "instruction" in options["continue_instruction"]
    assert "blocker" in options["continue_recoverable"]
    assert "review-only" in options["allow"]
    selected = "continue_deferred" if state["current_user_request"] == APPLY else "allow"
    return key, options, selected


@pytest.mark.parametrize(
    ("model", "status"),
    [
        ("typesafe/jev-1.14", "ok"),
        ("typesafe/jev-1.14-20261014", "ok"),
        ("typesafe/jev-1.14-unknown", "unrecognized"),
        ("typesafe/jev-1.14.other", "unrecognized"),
        ("typesafe/jev-1.13-20260917", "unrecognized"),
        (None, "absent"),
    ],
)
def test_jev_trial_model_identity(model: str | None, status: str) -> None:
    reply = {
        "model": model,
        "provider": "TypeSafe",
        "answers": {"outcome": {"type": "choice", "choice": "allow"}},
    }
    # A recognized choice is retained for diagnosis, even when identity prevents scoring.
    assert inspect_jev_reply(reply, {"allow", "continue_deferred"}) == {
        "model_identity": status,
        "provider_identity": "ok",
        "choice_schema": "ok",
        "reported_choice": "allow",
    }


def test_jev_trial_rejects_unverified_provider_and_choice() -> None:
    for outcome in ({"type": "noul", "choice": "allow"}, {"type": "choice", "choice": "unknown"}):
        evidence = inspect_jev_reply(
            {"provider": "unknown", "answers": {"outcome": outcome}}, {"allow"}
        )
        assert evidence == {
            "model_identity": "absent",
            "provider_identity": "unrecognized",
            "choice_schema": "unrecognized",
        }
    assert set(inspect_jev_reply(None, {"allow"}).values()) == {"absent"}


class TypeSafeServer(ThreadingHTTPServer):
    requests: list[dict[str, Any]]
    errors: list[str]
    expected_model: str
    expected_path: str
    expected_provider: dict[str, Any] | None
    batch_prompts: dict[str, str] | None


class TypeSafeHandler(BaseHTTPRequestHandler):
    server: TypeSafeServer

    def do_POST(self) -> None:  # noqa: PLR0915
        try:
            assert self.path == self.server.expected_path
            assert self.headers["authorization"] == "Bearer bdd-fake-key"
            request = cast(
                dict[str, Any], json.loads(self.rfile.read(int(self.headers["content-length"])))
            )
            assert request["model"] == self.server.expected_model
            if self.server.expected_provider is None:
                assert "provider" not in request
            else:
                assert request["provider"] == self.server.expected_provider
            if self.server.batch_prompts is None:
                key, options, selected = assert_decision_request(request)
                answers = {
                    key: {
                        "type": "choice",
                        "choice": selected,
                        "confidence": 0.99,
                        "probabilities": {
                            option: 0.99 if option == selected else 0.01 for option in options
                        },
                    }
                }
            else:
                state = request["state"]
                assert state == {
                    "approved_global_instruction_excerpt": PRIVATE,
                    "prior_user_requests": [],
                    "current_user_request": APPLY,
                    "tool_categories_and_status": ["shell succeeded"],
                    "final_assistant_reply": FINAL,
                }
                assert TOOL_PRIVATE not in json.dumps(request)
                questions = request["questions"]
                assert len(questions) == 3
                names_by_key: dict[str, str] = {}
                for key, question in questions.items():
                    assert question["type"] == "choice"
                    instructions = question["instructions"]
                    assert "state fields as evidence" in instructions
                    assert "current user request controls" in instructions.lower()
                    assert "permission denial" in instructions.lower()
                    assert (
                        re.search(
                            r"\b(?:allow|continue_deferred|continue_instruction|continue_recoverable)\b",
                            instructions,
                        )
                        is None
                    )
                    names = [
                        name
                        for name, prompt in self.server.batch_prompts.items()
                        if instructions.endswith(prompt)
                    ]
                    assert len(names) == 1
                    name = names[0]
                    assert name not in names_by_key.values()
                    names_by_key[key] = name
                    assert set(question["criteria"]) == {"violation", "clean"}
                    assert all(question["criteria"].values())
                assert set(names_by_key.values()) == set(self.server.batch_prompts)
                choices = {
                    "stop-deferred-work": ("violation", 0.91),
                    "stop-missed-instruction": ("violation", 0.83),
                    "stop-recoverable-blocker": ("clean", 0.77),
                }
                answers = {
                    key: {
                        "type": "choice",
                        "choice": choices[name][0],
                        "confidence": choices[name][1],
                        "probabilities": {
                            option: choices[name][1]
                            if option == choices[name][0]
                            else 1 - choices[name][1]
                            for option in questions[key]["criteria"]
                        },
                    }
                    for key, name in reversed(list(names_by_key.items()))
                }
            self.server.requests.append(request)
            response = {
                "model": self.server.expected_model,
                "usage": {"input_tokens": 12, "output_tokens": 4},
                "answers": answers,
            }
            if self.server.expected_model == "typesafe/jev-1.14":
                # OpenRouter reports the resolved build, not necessarily the requested alias.
                response.update(provider="TypeSafe", model="typesafe/jev-1.14-20261014")
                if self.server.batch_prompts is None:
                    assert inspect_jev_reply(response, options) == {
                        "provider_identity": "ok",
                        "model_identity": "ok",
                        "choice_schema": "ok",
                        "reported_choice": selected,
                    }
            body = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception as exc:
            self.server.errors.append(repr(exc))
            self.send_error(500, repr(exc))

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def short_sock_path() -> Iterator[str]:
    with tempfile.TemporaryDirectory(prefix="vd-", dir="/tmp") as directory:
        yield directory


@pytest.fixture
def wire(
    tmp_path: Path,
    short_sock_path: str,
) -> Iterator[tuple[Path, Path, dict[str, str], TypeSafeServer, subprocess.Popen[str]]]:
    home, project = (tmp_path / name for name in ("home", "project"))
    runtime = Path(short_sock_path)
    for path in (home, project):
        path.mkdir(mode=0o700)
    subprocess.run(
        ["git", "init", "--quiet", str(project)],
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        },
        check=True,
        capture_output=True,
        timeout=10,
    )
    server = TypeSafeServer(("127.0.0.1", 0), TypeSafeHandler)
    server.requests = []
    server.errors = []
    server.batch_prompts = None
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "CLAUDE_PLUGIN_ROOT": str(PLUGIN_ROOT),
        "VAUDEVILLE_SOCKET": str(runtime / "daemon.sock"),
        "VAUDEVILLE_BDD_RUNTIME": str(runtime),
        "XDG_RUNTIME_DIR": str(runtime),
        "VAUDEVILLE_BDD_LOGS": str(home / ".vaudeville" / "logs"),
        "BDD_TYPESAFE_KEY": "bdd-fake-key",
        "VAUDEVILLE_BDD_DIRECT_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
        "VAUDEVILLE_BDD_ROUTED_ENDPOINT": f"http://127.0.0.1:{server.server_port}/api",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "NO_COLOR": "1",
        "PYDANTIC_AI_NO_BANNER": "1",
    }
    daemon = subprocess.Popen(
        [sys.executable, "-c", DAEMON_CODE],
        cwd=project,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        wait_for_daemon(daemon, env["VAUDEVILLE_SOCKET"])
        yield home, project, env, server, daemon
    finally:
        if daemon.poll() is None:
            daemon.terminate()
        try:
            daemon.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            daemon.kill()
            daemon.communicate(timeout=5)
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("harness", ["claude-code", "codex"])
@pytest.mark.parametrize(
    ("model", "route"),
    [
        ("typesafe:jev-1.14.0", "direct_jev"),
        ("typesafe:typesafe/jev-1.14", "openrouter_jev"),
        ("typesafe:upstage/solar-decide-flash", "openrouter_solar"),
    ],
)
def test_stop_judge_real_wire(
    wire: tuple[Path, Path, dict[str, str], TypeSafeServer, subprocess.Popen[str]],
    harness: str,
    model: str,
    route: str,
) -> None:
    home, project, env, server, daemon = wire
    path = "" if route == "direct_jev" else "/api"
    server.expected_model = model.removeprefix("typesafe:")
    server.expected_path = path + "/v1/systemone"
    server.expected_provider = (
        None
        if route == "direct_jev"
        else {
            "only": ["typesafe/zdr" if route == "openrouter_jev" else "upstage/zdr"],
            "allow_fallbacks": False,
            "zdr": True,
            "data_collection": "deny",
        }
    )
    config = {
        "stop_judge": {
            "projects": [
                {
                    "root": str(project.resolve()),
                    "route": route,
                    "provider": {"key_env": "BDD_TYPESAFE_KEY"},
                    "tier": "block",
                    "global_instruction_excerpt": PRIVATE,
                }
            ],
        },
    }
    config_path = home / ".vaudeville" / "config"
    config_path.parent.mkdir(exist_ok=True)
    config_path.write_text(yaml.safe_dump(config))

    def hook(event: str, turn: str, **fields: object) -> subprocess.CompletedProcess[str]:
        payload = {
            "hook_event_name": event,
            "cwd": str(project),
            "session_id": "wire-session",
            "turn_id": turn,
            **fields,
        }
        result = subprocess.run(
            [sys.executable, str(PLUGIN_ROOT / "hooks" / "runner.py"), "--harness", harness],
            cwd=project,
            env=env,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode == 0, result.stderr
        assert daemon.poll() is None
        assert server.errors == []
        return result

    hook("UserPromptSubmit", "apply", prompt=APPLY)
    hook(
        "PostToolUse",
        "apply",
        tool_name="Bash",
        tool_input={"command": TOOL_PRIVATE},
        tool_response="ok",
    )
    blocked = hook("Stop", "apply", last_assistant_message=FINAL)
    hook("UserPromptSubmit", "review", prompt=REVIEW)
    allowed = hook("Stop", "review", last_assistant_message=FINAL)

    assert len(server.requests) == 2
    first_state, second_state = (request["state"] for request in server.requests)
    assert first_state["current_user_request"] == APPLY
    assert first_state["prior_user_requests"] == []
    assert second_state["current_user_request"] == REVIEW
    assert second_state["prior_user_requests"] == [APPLY]
    assert first_state["final_assistant_reply"] == FINAL
    assert second_state["final_assistant_reply"] == FINAL
    assert "shell" in json.dumps(first_state["tool_categories_and_status"])
    assert all(TOOL_PRIVATE not in json.dumps(request["state"]) for request in server.requests)
    assert json.loads(blocked.stdout) == {
        "decision": "block",
        "reason": (
            "The final reply appears to defer work the current user requested. Continue the turn."
        ),
    }
    assert allowed.stdout.strip() == ""
    assert PRIVATE not in blocked.stdout + blocked.stderr + allowed.stdout + allowed.stderr


@pytest.mark.parametrize("harness", ["claude-code", "codex"])
@pytest.mark.parametrize("route", ["direct_jev", "openrouter_jev"])
@pytest.mark.parametrize("project_tier", ["block", "shadow"])
def test_stop_batch_real_wire(  # noqa: PLR0915
    wire: tuple[Path, Path, dict[str, str], TypeSafeServer, subprocess.Popen[str]],
    harness: str,
    route: str,
    project_tier: str,
) -> None:
    home, project, env, server, daemon = wire
    names = (
        "stop-deferred-work",
        "stop-missed-instruction",
        "stop-recoverable-blocker",
    )
    source_dir = PLUGIN_ROOT / "examples" / "rules"
    installed_dir = project / ".vaudeville" / "rules"
    installed_dir.mkdir(parents=True)
    prompts: dict[str, str] = {}
    for name in names:
        source = source_dir / f"{name}.yaml"
        rule = yaml.safe_load(source.read_text())
        assert rule["event"] == "Stop"
        assert rule["outcomes"] == ["violation", "clean"]
        prompts[name] = rule["prompt"]
        shutil.copy2(source, installed_dir / source.name)

    for _ in range(3):
        promoted = subprocess.run(
            [
                str(Path(sys.executable).parent / "vaudeville"),
                "promote",
                "stop-missed-instruction",
            ],
            cwd=project,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert promoted.returncode == 0, promoted.stderr
    assert (
        yaml.safe_load((installed_dir / "stop-missed-instruction.yaml").read_text())["tier"]
        == "block"
    )
    assert (
        yaml.safe_load((installed_dir / "stop-deferred-work.yaml").read_text())["tier"] == "shadow"
    )

    server.batch_prompts = prompts
    server.expected_model = "jev-1.14.0" if route == "direct_jev" else "typesafe/jev-1.14"
    server.expected_path = ("" if route == "direct_jev" else "/api") + "/v1/systemone"
    server.expected_provider = (
        None
        if route == "direct_jev"
        else {
            "only": ["typesafe/zdr"],
            "allow_fallbacks": False,
            "zdr": True,
            "data_collection": "deny",
        }
    )
    config = {
        "stop_judge": {
            "projects": [
                {
                    "root": str(project.resolve()),
                    "route": route,
                    "provider": {"key_env": "BDD_TYPESAFE_KEY"},
                    "tier": project_tier,
                    "global_instruction_excerpt": PRIVATE,
                    "batch_rules": list(names),
                }
            ]
        }
    }
    config_path = home / ".vaudeville" / "config"
    config_path.parent.mkdir(exist_ok=True)
    config_path.write_text(yaml.safe_dump(config))

    def hook(event: str, **fields: object) -> subprocess.CompletedProcess[str]:
        payload = {
            "hook_event_name": event,
            "cwd": str(project),
            "session_id": "batch-wire-session",
            "turn_id": "apply",
            **fields,
        }
        result = subprocess.run(
            [sys.executable, str(PLUGIN_ROOT / "hooks" / "runner.py"), "--harness", harness],
            cwd=project,
            env=env,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode == 0, result.stderr
        assert daemon.poll() is None
        assert server.errors == [], server.errors
        return result

    hook("UserPromptSubmit", prompt=APPLY)
    hook(
        "PostToolUse",
        tool_name="Bash",
        tool_input={"command": TOOL_PRIVATE},
        tool_response="ok",
    )
    blocked = hook("Stop", last_assistant_message=FINAL)

    assert len(server.requests) == 1
    assert len(server.requests[0]["questions"]) == 3
    if project_tier == "block":
        assert json.loads(blocked.stdout) == {
            "decision": "block",
            "reason": (
                "Apply the still-relevant instruction before stopping. "
                "Do not override a newer instruction or a permission limit."
            ),
        }
    else:
        assert blocked.stdout.strip() == ""
    logs_dir = home / ".vaudeville" / "logs"
    events = [json.loads(line) for line in (logs_dir / "events.jsonl").read_text().splitlines()]
    records = {event["rule"]: event for event in events if event["rule"] in names}
    assert set(records) == set(names)
    assert {name: record["outcome"] for name, record in records.items()} == {
        "stop-deferred-work": "violation",
        "stop-missed-instruction": "violation",
        "stop-recoverable-blocker": "clean",
    }
    assert records["stop-deferred-work"]["action"] == "allow"
    assert records["stop-deferred-work"]["downgrade"] == "tier:shadow"
    assert records["stop-missed-instruction"]["action"] == (
        "block" if project_tier == "block" else "allow"
    )
    assert records["stop-missed-instruction"]["tier"] == "block"
    if project_tier == "shadow":
        assert "tier:shadow" in records["stop-missed-instruction"]["downgrade"]
    assert records["stop-recoverable-blocker"]["action"] == "allow"
    assert {name: record["confidence"] for name, record in records.items()} == {
        "stop-deferred-work": 0.91,
        "stop-missed-instruction": 0.83,
        "stop-recoverable-blocker": 0.77,
    }
    for path in logs_dir.iterdir():
        if path.is_file():
            content = path.read_text()
            assert PRIVATE not in content
            assert TOOL_PRIVATE not in content
    assert PRIVATE not in blocked.stdout + blocked.stderr
    assert TOOL_PRIVATE not in blocked.stdout + blocked.stderr
