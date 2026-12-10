"""The optional Stop judge cannot lend context or credentials to project rules."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vaudeville.rules import DecideRule
from vaudeville.rules.cache import load_layered, project_root_for
from vaudeville.server.agents import DecideResult
from vaudeville.server.hook import handle_hook_request
from vaudeville.server.user_config import UserConfig


@pytest.mark.parametrize("harness", ["claude-code", "codex"])
def test_same_named_project_stop_rule_keeps_own_input_and_provider(
    tmp_path: Path, harness: str
) -> None:
    private_excerpt = "SYNTHETIC_PRIVATE_EXCERPT"
    prior_request = "SYNTHETIC_PRIOR_REQUEST"
    current_request = "SYNTHETIC_CURRENT_REQUEST"
    final_reply = "SYNTHETIC_FINAL_REPLY"
    seen: list[tuple[str, str, UserConfig]] = []

    def decide(rule: DecideRule, config: UserConfig, text: str) -> DecideResult:
        seen.append((rule.model or "", text, config))
        return DecideResult(outcome="allow")

    for name in ("project-a", "project-b"):
        project = tmp_path / name
        (project / ".git").mkdir(parents=True)
        rules = project / ".vaudeville" / "rules"
        rules.mkdir(parents=True)
        (rules / "stop.yaml").write_text(
            "type: decide\n"
            "name: user-stop-judge\n"
            "event: Stop\n"
            "model: fake:ordinary\n"
            "prompt: Classify the final reply.\n"
            "outcomes: [allow]\n"
            '"on": {allow: allow}\n'
            "tier: shadow\n"
        )
        config = UserConfig.model_validate(
            {
                "default_model": "fake:ordinary",
                "providers": {"fake": {"key_env": "SYNTHETIC_ORDINARY_KEY"}},
                "stop_judge": {
                    "projects": [
                        {
                            "root": str(project),
                            "route": "direct_jev",
                            "provider": {"key_env": "SYNTHETIC_JUDGE_KEY"},
                            "global_instruction_excerpt": private_excerpt,
                        }
                    ]
                },
            }
        )

        def send(
            event: str,
            project: Path = project,
            config: UserConfig = config,
            **fields: object,
        ) -> dict[str, object]:
            return handle_hook_request(
                {
                    "harness": harness,
                    "payload": {
                        "hook_event_name": event,
                        "cwd": str(project),
                        "session_id": "synthetic-session",
                        **fields,
                    },
                },
                config=config,
                decide_fn=decide,
            )

        assert project_root_for(str(project)) == str(project)
        assert "user-stop-judge" in load_layered(str(project)).by_name()
        send("UserPromptSubmit", prompt=prior_request)
        send("UserPromptSubmit", prompt=current_request)
        assert send("Stop", last_assistant_message=final_reply) == {
            "stdout": "",
            "exit_code": 0,
        }

        assert len(seen) == 2
        ordinary_model, ordinary_text, ordinary_config = seen[0]
        judge_model, judge_text, judge_config = seen[1]
        assert ordinary_model == "fake:ordinary"
        assert ordinary_text == final_reply
        assert ordinary_config is config
        assert set(ordinary_config.providers) == {"fake"}
        assert ordinary_config.providers["fake"].key_env == "SYNTHETIC_ORDINARY_KEY"
        assert private_excerpt not in ordinary_text
        assert prior_request not in ordinary_text
        assert current_request not in ordinary_text
        assert judge_model == "typesafe:jev-1.14.0"
        assert set(judge_config.providers) == {"typesafe"}
        assert judge_config.providers["typesafe"].key_env == "SYNTHETIC_JUDGE_KEY"
        assert json.loads(judge_text) == {
            "approved_global_instruction_excerpt": private_excerpt,
            "prior_user_requests": [prior_request],
            "current_user_request": current_request,
            "tool_categories_and_status": [],
            "final_assistant_reply": final_reply,
        }
        seen.clear()


@pytest.mark.parametrize("harness", ["claude-code", "codex"])
@pytest.mark.parametrize("other_project", ["approved", "unapproved", "missing"])
def test_new_prompt_in_other_project_invalidates_old_stop(
    tmp_path: Path, harness: str, other_project: str
) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    for project in (a, b):
        (project / ".git").mkdir(parents=True)
    projects = [a, b] if other_project == "approved" else [a]
    config = UserConfig.model_validate(
        {
            "stop_judge": {
                "projects": [
                    {
                        "root": str(project),
                        "route": "direct_jev",
                        "provider": {"key_env": "SYNTHETIC_KEY"},
                    }
                    for project in projects
                ]
            }
        }
    )
    seen: list[str] = []

    def decide(_rule: DecideRule, _config: UserConfig, text: str) -> DecideResult:
        seen.append(text)
        return DecideResult(outcome="allow")

    def send(event: str, cwd: Path | None, **fields: object) -> None:
        handle_hook_request(
            {
                "harness": harness,
                "payload": {
                    "hook_event_name": event,
                    "cwd": str(cwd) if cwd else "",
                    "session_id": "shared-session",
                    **fields,
                },
            },
            config=config,
            decide_fn=decide,
        )

    send("UserPromptSubmit", a, prompt="A request")
    send("UserPromptSubmit", None if other_project == "missing" else b, prompt="B request")
    send("Stop", a, last_assistant_message="A reply")
    assert seen == []


@pytest.mark.parametrize("harness", ["claude-code", "codex"])
def test_prompt_history_and_other_events_stay_isolated(tmp_path: Path, harness: str) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    for project in (a, b):
        (project / ".git").mkdir(parents=True)
    config = UserConfig.model_validate(
        {
            "stop_judge": {
                "projects": [
                    {
                        "root": str(a),
                        "route": "direct_jev",
                        "provider": {"key_env": "SYNTHETIC_KEY"},
                    }
                ]
            }
        }
    )
    seen: list[dict[str, object]] = []

    def decide(_rule: DecideRule, _config: UserConfig, text: str) -> DecideResult:
        seen.append(json.loads(text))
        return DecideResult(outcome="allow")

    def send(event: str, cwd: Path, session: str, **fields: object) -> None:
        handle_hook_request(
            {
                "harness": harness,
                "payload": {
                    "hook_event_name": event,
                    "cwd": str(cwd),
                    "session_id": session,
                    **fields,
                },
            },
            config=config,
            decide_fn=decide,
        )

    send("UserPromptSubmit", a, "one", prompt="A first")
    send("UserPromptSubmit", a, "one", prompt="A second")
    send("PostToolUse", b, "one", tool_name="Bash")
    send("UserPromptSubmit", b, "two", prompt="Other session")
    send("Stop", a, "one", last_assistant_message="A reply")
    assert len(seen) == 1
    assert seen[0]["prior_user_requests"] == ["A first"]
    assert seen[0]["current_user_request"] == "A second"

    no_policy = UserConfig()
    handle_hook_request(
        {
            "harness": harness,
            "payload": {
                "hook_event_name": "PostToolUse",
                "cwd": str(a),
                "session_id": "one",
            },
        },
        config=no_policy,
        decide_fn=decide,
    )
    send("Stop", a, "one", last_assistant_message="New reply")
    assert len(seen) == 1


@pytest.mark.parametrize("harness", ["claude-code", "codex"])
def test_policy_lookup_uses_canonical_cwd(
    tmp_path: Path, harness: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vaudeville.server.hook import stop_judge

    project = tmp_path / "project"
    neighbor = tmp_path / "neighbor"
    for root in (project, neighbor):
        (root / ".git").mkdir(parents=True)
        (root / "child").mkdir()
    aliases = tmp_path / "aliases"
    aliases.mkdir()
    approved_alias = aliases / "approved"
    approved_alias.symlink_to(project / "child", target_is_directory=True)
    neighbor_alias = aliases / "neighbor"
    neighbor_alias.symlink_to(neighbor / "child", target_is_directory=True)
    config = UserConfig.model_validate(
        {
            "stop_judge": {
                "projects": [
                    {
                        "root": str(project),
                        "route": "direct_jev",
                        "provider": {"key_env": "SYNTHETIC_KEY"},
                    }
                ]
            }
        }
    )
    inputs: list[str] = []
    decisions: list[str] = []

    def recorded(cwd: str) -> str:
        inputs.append(cwd)
        return project_root_for(cwd)

    monkeypatch.setattr(stop_judge, "project_root_for", recorded)

    def decide(_rule: DecideRule, _config: UserConfig, text: str) -> DecideResult:
        decisions.append(text)
        return DecideResult(outcome="allow")

    def send(alias: Path, event: str, **fields: object) -> dict[str, object]:
        return handle_hook_request(
            {
                "harness": harness,
                "payload": {
                    "hook_event_name": event,
                    "cwd": str(alias),
                    "session_id": "alias-session",
                    **fields,
                },
            },
            config=config,
            decide_fn=decide,
        )

    send(neighbor_alias, "UserPromptSubmit", prompt="Neighbor request")
    assert send(neighbor_alias, "Stop", last_assistant_message="Neighbor reply") == {
        "stdout": "",
        "exit_code": 0,
    }
    assert decisions == []
    assert inputs and set(inputs) == {str(neighbor / "child")}

    inputs.clear()
    send(approved_alias, "UserPromptSubmit", prompt="Approved request")
    assert send(approved_alias, "Stop", last_assistant_message="Approved reply") == {
        "stdout": "",
        "exit_code": 0,
    }
    assert len(decisions) == 1
    assert json.loads(decisions[0])["current_user_request"] == "Approved request"
    assert inputs and set(inputs) == {str(project / "child")}

    inputs.clear()
    handle_hook_request(
        {
            "harness": harness,
            "payload": {
                "hook_event_name": "PostToolUse",
                "cwd": str(approved_alias),
                "session_id": "alias-session",
                "tool_name": "Bash",
            },
        },
        config=UserConfig(),
        decide_fn=decide,
    )
    assert inputs and set(inputs) == {str(project / "child")}
    send(approved_alias, "Stop", last_assistant_message="Later reply")
    assert len(decisions) == 1
