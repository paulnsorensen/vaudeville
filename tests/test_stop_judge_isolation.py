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
