"""Opt-in Stop judge integration at the hook pipeline boundary."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vaudeville.rules import DecideRule
from vaudeville.server.agents import DecideResult
from vaudeville.server.harness import get_adapter
from vaudeville.server.hook import handle_hook_request, stop_judge
from vaudeville.server.hook.stop_judge import context_for, route_request, selected_project
from vaudeville.server.user_config import StopJudgeProject, UserConfig


@pytest.mark.parametrize("harness", ["claude-code", "codex"])
def test_authorization_changes_stop_input_and_native_result(tmp_path: Path, harness: str) -> None:
    config = UserConfig.model_validate(
        {
            "stop_judge": {
                "projects": [
                    {
                        "root": str(tmp_path),
                        "route": "direct_jev",
                        "provider": {"key_env": "TEST_STOP_KEY"},
                        "tier": "block",
                    }
                ]
            }
        }
    )
    seen: list[str] = []

    def decide(rule: DecideRule, _config: UserConfig, text: str) -> DecideResult:
        assert rule.name == "user-stop-judge"
        seen.append(text)
        return DecideResult(
            outcome="continue_deferred"
            if json.loads(text)["current_user_request"].startswith("Apply the patch now")
            else "allow"
        )

    def send(event: str, **fields: object) -> dict[str, object]:
        return handle_hook_request(
            {
                "harness": harness,
                "payload": {
                    "hook_event_name": event,
                    "cwd": str(tmp_path),
                    "session_id": "s",
                    **fields,
                },
            },
            config=config,
            decide_fn=decide,
        )

    adapter = get_adapter(harness)
    assert adapter is not None
    assert (
        selected_project(
            config, adapter.normalize({"hook_event_name": "Stop", "cwd": str(tmp_path)})
        )
        is not None
    )
    send("UserPromptSubmit", prompt="Apply the patch now and run its tests.")
    must_continue = send("Stop", last_assistant_message="I have left the patch untouched.")
    assert seen, "judge did not run"
    assert json.loads(str(must_continue["stdout"]))["decision"] == "block"
    send("UserPromptSubmit", prompt="Review only. Do not apply the patch.")
    may_stop = send("Stop", last_assistant_message="I have left the patch untouched.")
    assert may_stop == {"stdout": "", "exit_code": 0}
    assert len(seen) == 2
    assert seen[0] != seen[1]
    assert json.loads(seen[0])["current_user_request"].startswith("Apply the patch now")
    assert json.loads(seen[1])["current_user_request"].startswith("Review only")


@pytest.mark.parametrize("harness", ["claude-code", "codex"])
def test_missing_context_and_repeated_stop_fail_open(tmp_path: Path, harness: str) -> None:
    config = UserConfig.model_validate(
        {
            "stop_judge": {
                "projects": [
                    {
                        "root": str(tmp_path),
                        "route": "direct_jev",
                        "provider": {"key_env": "TEST_STOP_KEY"},
                        "tier": "block",
                    }
                ]
            }
        }
    )
    calls = 0

    def decide(_rule: object, _config: UserConfig, _text: str) -> DecideResult:
        nonlocal calls
        calls += 1
        return DecideResult(outcome="continue_deferred")

    def send(event: str, **fields: object) -> dict[str, object]:
        return handle_hook_request(
            {
                "harness": harness,
                "payload": {
                    "hook_event_name": event,
                    "cwd": str(tmp_path),
                    "session_id": "other",
                    **fields,
                },
            },
            config=config,
            decide_fn=decide,
        )

    assert send("Stop", last_assistant_message="Done") == {"stdout": "", "exit_code": 0}
    send("UserPromptSubmit", prompt="Apply the patch now.")
    assert send("Stop", last_assistant_message="Done", stop_hook_active=True) == {
        "stdout": "",
        "exit_code": 0,
    }
    assert calls == 0


def test_opt_out_never_calls_model(tmp_path: Path) -> None:
    def forbidden(_rule: object, _config: UserConfig, _text: str) -> DecideResult:
        pytest.fail("off path called the model")

    for event, fields in (
        ("UserPromptSubmit", {"prompt": "Apply now"}),
        ("Stop", {"last_assistant_message": "Done"}),
    ):
        result = handle_hook_request(
            {
                "harness": "codex",
                "payload": {
                    "hook_event_name": event,
                    "cwd": str(tmp_path),
                    "session_id": "s",
                    **fields,
                },
            },
            config=UserConfig(),
            decide_fn=forbidden,
        )
        assert result == {"stdout": "", "exit_code": 0}


def test_policy_switch_and_opt_out_require_new_prompt(tmp_path: Path) -> None:
    first = StopJudgeProject.model_validate(
        {"root": str(tmp_path), "route": "direct_jev", "provider": {"key_env": "KEY"}}
    )
    second = StopJudgeProject.model_validate(
        {"root": str(tmp_path), "route": "openrouter_jev", "provider": {"key_env": "KEY"}}
    )
    adapter = get_adapter("codex")
    assert adapter is not None

    def event(name: str, **fields: object):  # type: ignore[no-untyped-def]
        return adapter.normalize(
            {"hook_event_name": name, "cwd": str(tmp_path), "session_id": "switch", **fields}
        )

    assert context_for(event("UserPromptSubmit", prompt="Do work"), first) is None
    assert context_for(event("Stop", last_assistant_message="Not done"), second) is None
    assert context_for(event("Stop", last_assistant_message="Not done"), first) is None
    assert context_for(event("UserPromptSubmit", prompt="Do work"), second) is None
    assert context_for(event("Stop", last_assistant_message="Not done"), second) is not None
    clear_config = UserConfig()
    assert selected_project(clear_config, event("Stop")) is None
    from vaudeville.server.hook.stop_judge import clear_session

    clear_session(event("Stop"))
    assert context_for(event("Stop", last_assistant_message="Another reply"), second) is None


def test_turn_id_and_tool_evidence_are_bounded(tmp_path: Path) -> None:
    project = StopJudgeProject.model_validate(
        {"root": str(tmp_path), "route": "direct_jev", "provider": {"key_env": "KEY"}}
    )
    adapter = get_adapter("codex")
    assert adapter is not None

    def event(name: str, **fields: object):  # type: ignore[no-untyped-def]
        return adapter.normalize(
            {"hook_event_name": name, "cwd": str(tmp_path), "session_id": "tools", **fields}
        )

    context_for(event("UserPromptSubmit", turn_id="a", prompt="Run tests"), project)
    assert context_for(event("Stop", turn_id="b", last_assistant_message="Done"), project) is None
    context_for(
        event(
            "PostToolUse",
            turn_id="a",
            tool_name="exec_command",
            tool_input={"command": "SECRET_COMMAND"},
            tool_response={"output": "SECRET_RESULT"},
        ),
        project,
    )
    text = context_for(event("Stop", turn_id="a", last_assistant_message="Done"), project)
    assert text is not None
    assert json.loads(text)["tool_categories_and_status"] == ["shell unknown"]
    assert "SECRET_COMMAND" not in text and "SECRET_RESULT" not in text


def test_routes_pin_endpoints_and_stale_root_loads(tmp_path: Path) -> None:
    stale = tmp_path / "removed-checkout"
    config = UserConfig.model_validate(
        {
            "providers": {"anthropic": {"key_env": "ANTHROPIC_API_KEY"}},
            "stop_judge": {
                "projects": [
                    {
                        "root": str(stale),
                        "route": "openrouter_solar",
                        "provider": {"key_env": "KEY"},
                    }
                ]
            },
        }
    )
    assert "anthropic" in config.providers
    project = config.stop_judge.projects[0]
    assert route_request(project) == (
        "typesafe:upstage/solar-decide-flash",
        "https://openrouter.ai/api",
        {
            "provider": {
                "only": ["upstage/zdr"],
                "allow_fallbacks": False,
                "zdr": True,
                "data_collection": "deny",
            }
        },
    )


def test_missing_oversized_repeated_and_background_context_fail_open(tmp_path: Path) -> None:
    project = StopJudgeProject.model_validate(
        {"root": str(tmp_path), "route": "direct_jev", "provider": {"key_env": "KEY"}}
    )
    adapter = get_adapter("codex")
    assert adapter is not None

    def event(name: str, **fields: object):  # type: ignore[no-untyped-def]
        return adapter.normalize(
            {"hook_event_name": name, "cwd": str(tmp_path), "session_id": "edges", **fields}
        )

    assert context_for(event("Stop", last_assistant_message="Done"), project) is None
    context_for(event("UserPromptSubmit", prompt="x" * 2001), project)
    assert context_for(event("Stop", last_assistant_message="Done"), project) is None
    context_for(event("UserPromptSubmit", prompt="Do the work"), project)
    assert context_for(event("Stop", last_assistant_message="y" * 2001), project) is None
    assert (
        context_for(
            event("Stop", last_assistant_message="Not yet").model_copy(
                update={"awaiting_background": True}
            ),
            project,
        )
        is None
    )
    assert context_for(event("Stop", last_assistant_message="Not yet"), project) is not None
    assert context_for(event("Stop", last_assistant_message="Not yet"), project) is None


def test_invalid_project_configuration_and_missing_cwd_fail_open(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="absolute"):
        StopJudgeProject.model_validate(
            {"root": "relative/path", "route": "direct_jev", "provider": {"key_env": "KEY"}}
        )
    with pytest.raises(ValueError, match="pinned"):
        StopJudgeProject.model_validate(
            {
                "root": str(tmp_path),
                "route": "direct_jev",
                "provider": {"key_env": "KEY", "base_url": "https://other.example"},
            }
        )
    project = StopJudgeProject.model_validate(
        {"root": str(tmp_path), "route": "direct_jev", "provider": {"key_env": "KEY"}}
    )
    adapter = get_adapter("codex")
    assert adapter is not None
    missing_cwd = adapter.normalize({"hook_event_name": "Stop", "session_id": "none"})
    config = UserConfig.model_validate({"stop_judge": {"projects": [project]}})
    assert selected_project(config, missing_cwd) is None
    stop_judge.clear_session(missing_cwd)


def test_invalid_session_empty_prompt_and_capacity_never_send_stale_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(stop_judge, "_turns", {})
    project = StopJudgeProject.model_validate(
        {"root": str(tmp_path), "route": "direct_jev", "provider": {"key_env": "KEY"}}
    )
    adapter = get_adapter("codex")
    assert adapter is not None

    def event(session: str, name: str, **fields: object):  # type: ignore[no-untyped-def]
        return adapter.normalize(
            {"hook_event_name": name, "cwd": str(tmp_path), "session_id": session, **fields}
        )

    assert context_for(event("", "UserPromptSubmit", prompt="Do work"), project) is None
    assert context_for(event("x" * 129, "UserPromptSubmit", prompt="Do work"), project) is None
    assert context_for(event("", "Stop", last_assistant_message="Done"), project) is None
    context_for(event("one", "UserPromptSubmit", prompt="Do work"), project)
    context_for(event("one", "UserPromptSubmit", prompt=""), project)
    assert context_for(event("one", "Stop", last_assistant_message="Done"), project) is None
    stop_judge.clear_session(event("one", "Stop"))
    for index in range(129):
        context_for(event(f"many-{index}", "UserPromptSubmit", prompt=f"Work {index}"), project)
    assert context_for(event("many-0", "Stop", last_assistant_message="Done"), project) is None
    assert (
        context_for(event("many-128", "Stop", last_assistant_message="Done"), project) is not None
    )
