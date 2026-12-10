"""Batch Stop selection must not disable unrelated hook events."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vaudeville.rules import DecideRule
from vaudeville.server.agents import DecideResult
from vaudeville.server.hook import handle_hook_request
from vaudeville.server.user_config import UserConfig


def test_listed_non_stop_rule_still_evaluates_on_its_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    rules = project / ".vaudeville" / "rules"
    rules.mkdir(parents=True)
    (rules / "guard.yaml").write_text(
        "name: guard\n"
        "type: decide\n"
        "event: PreToolUse\n"
        "model: typesafe:jev-1.14.0\n"
        "prompt: Is this unsafe?\n"
        "outcomes: [violation, clean]\n"
        '"on": {violation: block}\n'
        "tier: block\n"
    )
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    config = UserConfig.model_validate(
        {
            "stop_judge": {
                "projects": [
                    {
                        "root": str(project),
                        "route": "direct_jev",
                        "provider": {"key_env": "UNSET_BATCH_TEST_KEY"},
                        "batch_rules": ["guard"],
                    }
                ]
            }
        }
    )
    calls: list[str] = []

    def decide(rule: DecideRule, _config: UserConfig, text: str) -> DecideResult:
        calls.append(rule.name)
        assert text == "unsafe command"
        return DecideResult(outcome="violation")

    result = handle_hook_request(
        {
            "harness": "claude-code",
            "payload": {
                "hook_event_name": "PreToolUse",
                "cwd": str(project),
                "tool_name": "Bash",
                "tool_input": {"command": "unsafe command"},
            },
        },
        config=config,
        decide_fn=decide,
    )
    assert calls == ["guard"]
    assert json.loads(str(result["stdout"]))["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    ("batch_rules", "with_context"),
    [(["guard"], False), ([], True)],
)
def test_batch_selection_never_falls_back_to_ordinary_or_legacy_judge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    batch_rules: list[str],
    with_context: bool,
) -> None:
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    rules = project / ".vaudeville" / "rules"
    rules.mkdir(parents=True)
    (rules / "guard.yaml").write_text(
        "name: guard\n"
        "type: decide\n"
        "event: Stop\n"
        "model: typesafe:jev-1.14.0\n"
        "prompt: Is the answer incomplete?\n"
        "outcomes: [violation, clean]\n"
        '"on": {violation: block}\n'
        "tier: block\n"
    )
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    config = UserConfig.model_validate(
        {
            "stop_judge": {
                "projects": [
                    {
                        "root": str(project),
                        "route": "direct_jev",
                        "provider": {"key_env": "UNSET_BATCH_TEST_KEY"},
                        "batch_rules": batch_rules,
                    }
                ]
            }
        }
    )

    calls: list[str] = []

    def decide(rule: DecideRule, _config: UserConfig, _text: str) -> DecideResult:
        calls.append(rule.name)
        assert batch_rules == [] and rule.name == "guard"
        return DecideResult(outcome="clean")

    def send(event: str, **fields: object) -> dict[str, object]:
        return handle_hook_request(
            {
                "harness": "claude-code",
                "payload": {
                    "hook_event_name": event,
                    "cwd": str(project),
                    "session_id": "batch-no-fallback",
                    **fields,
                },
            },
            config=config,
            decide_fn=decide,
        )

    if with_context:
        send("UserPromptSubmit", prompt="Finish the task now.")
    assert send("Stop", last_assistant_message="Not yet") == {
        "stdout": "",
        "exit_code": 0,
    }
    assert calls == (["guard"] if batch_rules == [] else [])


@pytest.mark.parametrize(
    ("route", "batch_rules", "error"),
    [
        ("direct_jev", ["same", "same"], "distinct"),
        ("direct_jev", [""], "empty"),
        ("openrouter_solar", [], "Jev route"),
    ],
)
def test_batch_policy_rejects_invalid_selection(
    tmp_path: Path, route: str, batch_rules: list[str], error: str
) -> None:
    with pytest.raises(ValueError, match=error):
        UserConfig.model_validate(
            {
                "stop_judge": {
                    "projects": [
                        {
                            "root": str(tmp_path),
                            "route": route,
                            "provider": {"key_env": "KEY"},
                            "batch_rules": batch_rules,
                        }
                    ]
                }
            }
        )


def test_ineligible_selected_rule_cannot_run_or_be_escalated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    rules = project / ".vaudeville" / "rules"
    rules.mkdir(parents=True)
    (rules / "selected.yaml").write_text(
        "name: selected\n"
        "type: decide\n"
        "event: Stop\n"
        "model: typesafe:jev-1.14.0\n"
        "prompt: Does this require a command?\n"
        "outcomes: [violation, clean]\n"
        '"on":\n'
        "  violation:\n"
        "    action: run\n"
        "    command: notify\n"
        "tier: block\n"
    )
    (rules / "caller.yaml").write_text(
        "name: caller\n"
        "type: decide\n"
        "event: Stop\n"
        "model: typesafe:jev-1.14.0\n"
        "prompt: Does this need escalation?\n"
        "outcomes: [violation, clean]\n"
        '"on":\n'
        "  violation:\n"
        "    action: escalate\n"
        "    rule: selected\n"
        "tier: block\n"
    )
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    config = UserConfig.model_validate(
        {
            "stop_judge": {
                "projects": [
                    {
                        "root": str(project),
                        "route": "direct_jev",
                        "provider": {"key_env": "UNSET_BATCH_TEST_KEY"},
                        "batch_rules": ["selected"],
                        "tier": "block",
                    }
                ]
            },
            "commands": {"notify": ["/bin/true"]},
        }
    )
    calls: list[str] = []

    def decide(rule: DecideRule, _config: UserConfig, _text: str) -> DecideResult:
        calls.append(rule.name)
        assert rule.name == "caller"
        return DecideResult(outcome="violation")

    def send(event: str, **fields: object) -> dict[str, object]:
        return handle_hook_request(
            {
                "harness": "claude-code",
                "payload": {
                    "hook_event_name": event,
                    "cwd": str(project),
                    "session_id": "unsafe-selected",
                    **fields,
                },
            },
            config=config,
            decide_fn=decide,
        )

    send("UserPromptSubmit", prompt="Finish now")
    assert send("Stop", last_assistant_message="Not done") == {
        "stdout": "",
        "exit_code": 0,
    }
    assert calls == ["caller"]
