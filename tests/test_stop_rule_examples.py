"""Schema and selection checks for the bundled Stop decision examples."""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import httpx2
import pytest
import yaml
from pydantic_ai.models.typesafe import TypeSafeModel
from pydantic_ai.providers.typesafe import TypeSafeProvider

from vaudeville.rules import DecideRule, load_rule_file, load_rules_layered
from vaudeville.server.agents import DecideResult, build_decide_agent
from vaudeville.server.hook import handle_hook_request
from vaudeville.server.user_config import UserConfig

_EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "rules"
_NAMES = (
    "stop-deferred-work",
    "stop-missed-instruction",
    "stop-recoverable-blocker",
)
_STATE_FIELDS = {
    "current_user_request",
    "prior_user_requests",
    "approved_global_instruction_excerpt",
    "tool_categories_and_status",
    "final_assistant_reply",
}


@pytest.mark.parametrize("name", _NAMES)
def test_stop_example_cases_contrast_scope(name: str) -> None:
    rule = load_rule_file(_EXAMPLES / f"{name}.yaml")
    assert isinstance(rule, DecideRule)
    assert {case.outcome for case in rule.test_cases} == {"violation", "clean"}
    assert len(rule.test_cases) >= 10
    cases = [yaml.safe_load(case.text) for case in rule.test_cases]
    contextual = cases[:8]
    assert all(isinstance(case, dict) and set(case) == _STATE_FIELDS for case in contextual)
    for index in range(0, 8, 2):
        left, right = contextual[index : index + 2]
        assert [rule.test_cases[index + offset].outcome for offset in (0, 1)] == [
            "violation",
            "clean",
        ]
        assert left["final_assistant_reply"] == right["final_assistant_reply"]
        assert sum(left[field] != right[field] for field in _STATE_FIELDS) == 1
    assert all(
        isinstance(case["tool_categories_and_status"], list)
        and all(isinstance(status, str) for status in case["tool_categories_and_status"])
        for case in contextual
    )
    final_only = cases[8:]
    assert len(final_only) >= 2
    assert all(isinstance(case, str) for case in final_only)
    assert {case.outcome for case in rule.test_cases[8:]} == {"violation", "clean"}


@pytest.mark.parametrize("name", _NAMES)
@pytest.mark.parametrize("harness", ["claude-code", "codex"])
def test_stop_example_is_independent_decide_rule(
    name: str, harness: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _EXAMPLES / f"{name}.yaml"
    assert source.is_file()
    rule = load_rule_file(source)
    assert isinstance(rule, DecideRule)
    assert rule.name == name
    assert rule.event == "Stop"
    assert rule.model == "typesafe:jev-1.14.0"
    assert rule.tier == "shadow"
    assert rule.outcomes == ["violation", "clean"]
    assert rule.on["violation"].action == "block"

    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    project_rules = project / ".vaudeville" / "rules"
    project_rules.mkdir(parents=True)
    shutil.copy2(source, project_rules / source.name)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    ruleset = load_rules_layered(str(project))
    assert set(ruleset.by_name()) == {name}
    assert [selected.name for selected in ruleset.for_event("Stop")] == [name]
    assert ruleset.for_event("PreToolUse") == []

    seen: list[tuple[str, str]] = []

    def synthetic_decide(selected: DecideRule, config: UserConfig, text: str) -> DecideResult:
        del config
        seen.append((selected.name, text))
        return DecideResult(outcome="violation")

    reply = "Synthetic final reply for ordinary Stop routing."
    result = handle_hook_request(
        {
            "op": "hook",
            "harness": harness,
            "event": "Stop",
            "cwd": str(project),
            "payload": {
                "hook_event_name": "Stop",
                "cwd": str(project),
                "last_assistant_message": reply,
            },
        },
        config=UserConfig(),
        decide_fn=synthetic_decide,
    )
    assert seen == [(name, reply)]
    assert result == {"stdout": "", "exit_code": 0}


@pytest.mark.parametrize("name", _NAMES)
def test_ordinary_jev_example_still_asks_only_for_the_outcome(name: str) -> None:
    rule = load_rule_file(_EXAMPLES / f"{name}.yaml")
    assert isinstance(rule, DecideRule)
    calls = 0

    def reply(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        assert set(json.loads(request.content)["questions"]) == {"outcome"}
        return httpx2.Response(
            200,
            json={
                "model": "jev-1.14.0",
                "usage": {"input_tokens": 1, "output_tokens": 1},
                "answers": {
                    "outcome": {
                        "type": "choice",
                        "choice": "clean",
                        "confidence": 0.9,
                        "probabilities": {"clean": 0.9, "violation": 0.1},
                    }
                },
            },
        )

    async def run() -> str:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(reply)) as http:
            provider = TypeSafeProvider(api_key="synthetic", http_client=http)
            agent = build_decide_agent(rule, TypeSafeModel("jev-1.14.0", provider=provider))
            result = await agent.run("The requested check passed.")
            return str(result.output.outcome)

    assert asyncio.run(run()) == "clean"
    assert calls == 1
