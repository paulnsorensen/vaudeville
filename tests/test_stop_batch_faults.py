"""Batch Stop SDK faults never reuse or invent per-rule evidence."""

from __future__ import annotations

import json
import logging
from functools import partial
from pathlib import Path
from typing import Any

import httpx2
import pytest
from typesafe_sdk import TypeSafeClient

from vaudeville.rules import DecideRule
from vaudeville.server.event_log import ClassificationEvent
from vaudeville.server.hook import handle_hook_request, stop_judge
from vaudeville.server.user_config import StopJudgeProject, UserConfig


def _project(tmp_path: Path) -> StopJudgeProject:
    return StopJudgeProject.model_validate(
        {
            "root": str(tmp_path),
            "route": "direct_jev",
            "provider": {"key_env": "TEST_BATCH_FAULT_KEY"},
            "tier": "block",
            "batch_rules": ["first", "second"],
        }
    )


def _rules() -> list[DecideRule]:
    return [
        DecideRule(name=name, event="Stop", prompt=f"Check {name}", outcomes=["bad", "good"])
        for name in ("first", "second")
    ]


def _answer(choice: str) -> dict[str, object]:
    return {
        "type": "choice",
        "choice": choice,
        "confidence": 0.9,
        "probabilities": {"bad": 0.9, "good": 0.1},
    }


@pytest.mark.parametrize(
    ("answers", "expected_names"),
    [
        ({"rule_0": _answer("bad")}, {"first"}),
        (
            {"rule_0": _answer("bad"), "rule_1": _answer("unsupported")},
            {"first"},
        ),
    ],
    ids=["missing-second", "invalid-second"],
)
def test_decide_stop_batch_missing_or_invalid_answer_keeps_only_valid_rule(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answers: dict[str, dict[str, object]],
    expected_names: set[str],
) -> None:
    secret = "PRIVATE_BATCH_PROVIDER_BODY"
    requests: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(
            200,
            json={
                "model": "jev-1.14.0",
                "usage": {"input_tokens": 1, "output_tokens": 1},
                "answers": answers,
                "provider_message": secret,
            },
        )

    monkeypatch.setenv("TEST_BATCH_FAULT_KEY", "local-test-key")
    monkeypatch.setattr(
        stop_judge,
        "TypeSafeClient",
        partial(TypeSafeClient, transport=httpx2.MockTransport(respond)),
    )
    result = stop_judge.decide_stop_batch(_project(tmp_path), '{"final":"answer"}', _rules())

    assert len(requests) == 1
    assert set(result) == expected_names
    assert result["first"].outcome == "bad"
    assert "second" not in result
    assert secret not in repr(result)


def test_decide_stop_batch_rejected_request_fails_open_without_provider_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "PRIVATE_BATCH_REJECTION_BODY"
    requests: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(504, text=secret)

    monkeypatch.setenv("TEST_BATCH_FAULT_KEY", "local-test-key")
    monkeypatch.setattr(
        stop_judge,
        "TypeSafeClient",
        partial(TypeSafeClient, transport=httpx2.MockTransport(respond)),
    )
    with caplog.at_level(logging.INFO):
        result = stop_judge.decide_stop_batch(_project(tmp_path), '{"final":"answer"}', _rules())

    assert len(requests) == 1
    assert result == {}
    assert secret not in repr(result)
    assert secret not in caplog.text


@pytest.mark.parametrize("invalid", [42, None, ["bad"]])
def test_decide_stop_batch_schema_invalid_answer_fails_open_for_entire_reply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    invalid: object,
) -> None:
    secret = "PRIVATE_BATCH_INVALID_RESPONSE"
    requests: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(
            200,
            json={
                "model": "jev-1.14.0",
                "usage": {"input_tokens": 1, "output_tokens": 1},
                "answers": {
                    "rule_0": _answer("bad"),
                    "rule_1": {**_answer("good"), "choice": invalid},
                },
                "provider_message": secret,
            },
        )

    monkeypatch.setenv("TEST_BATCH_FAULT_KEY", "local-test-key")
    monkeypatch.setattr(
        stop_judge,
        "TypeSafeClient",
        partial(TypeSafeClient, transport=httpx2.MockTransport(respond)),
    )
    with caplog.at_level(logging.INFO):
        result = stop_judge.decide_stop_batch(_project(tmp_path), '{"final":"answer"}', _rules())

    assert len(requests) == 1
    assert result == {}
    assert secret not in repr(result)
    assert secret not in caplog.text


def test_decide_stop_batch_without_key_makes_no_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(200, json={})

    monkeypatch.delenv("TEST_BATCH_FAULT_KEY", raising=False)
    monkeypatch.setattr(
        stop_judge,
        "TypeSafeClient",
        partial(TypeSafeClient, transport=httpx2.MockTransport(respond)),
    )
    assert stop_judge.decide_stop_batch(_project(tmp_path), '{"final":"answer"}', _rules()) == {}
    assert requests == []


def _serve_answer(monkeypatch: pytest.MonkeyPatch, answer: dict[str, object]) -> list[str]:
    requested: list[str] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requested.extend(json.loads(request.content)["questions"])
        return httpx2.Response(
            200,
            json={
                "model": "jev-1.14.0",
                "usage": {"input_tokens": 1, "output_tokens": 1},
                "answers": {"rule_0": answer},
            },
        )

    monkeypatch.setenv("TEST_BATCH_FAULT_KEY", "local-test-key")
    monkeypatch.setattr(
        stop_judge,
        "TypeSafeClient",
        partial(TypeSafeClient, transport=httpx2.MockTransport(respond)),
    )
    return requested


@pytest.mark.parametrize(
    "case",
    [(-0.1, {}, None), (0.22, {"bad": -0.1}, 0.22), (0.22, {"bad": 0.7}, 0.7)],
)
def test_decide_stop_batch_prefers_valid_probability_then_reported_confidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[float, dict[str, float], float | None],
) -> None:
    reported, probabilities, expected = case
    answer = _answer("bad")
    answer["confidence"] = reported
    answer["probabilities"] = probabilities
    _serve_answer(monkeypatch, answer)
    result = stop_judge.decide_stop_batch(_project(tmp_path), '{"final":"answer"}', _rules())
    assert result["first"].outcome == "bad"
    assert result["first"].confidence == expected


@pytest.mark.parametrize(
    "case", [("block", 0.22, False), ("block", 0.9, True), ("shadow", 0.9, False)]
)
def test_stop_response_respects_rule_confidence_and_project_tier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: tuple[str, float, bool]
) -> None:
    tier, confidence, should_block = case
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / ".git").mkdir()
    rules = tmp_path / ".vaudeville" / "rules"
    rules.mkdir(parents=True)
    (rules / "first.yaml").write_text(
        "name: first\nevent: Stop\ntype: decide\ntier: block\nmodel: typesafe:jev-1.14.0\n"
        "prompt: Was a requested check deferred?\noutcomes: [bad, good]\n"
        '"on": {bad: {action: block, text: Run the requested check.}}\n'
        "unsure: {below: 0.5, action: allow}\n"
    )
    settings = {**_project(tmp_path).model_dump(), "tier": tier, "batch_rules": ["first"]}
    config = UserConfig.model_validate({"stop_judge": {"projects": [settings]}})
    requested = _serve_answer(
        monkeypatch, {**_answer("bad"), "probabilities": {"bad": -0.1}, "confidence": confidence}
    )
    payload = {"cwd": str(tmp_path), "session_id": "confidence-gate"}
    for event in (
        {"hook_event_name": "UserPromptSubmit", "prompt": "Run the check."},
        {"hook_event_name": "Stop", "last_assistant_message": "You can run the check."},
    ):
        reply = handle_hook_request(
            {"harness": "codex", "payload": payload | event}, config=config
        )
    assert requested == ["rule_0"]
    assert reply["exit_code"] == 0
    if should_block:
        assert json.loads(str(reply["stdout"])) == {
            "decision": "block",
            "reason": "Run the requested check.",
        }
    else:
        assert reply["stdout"] == ""


class _Events:
    def __init__(self) -> None:
        self.items: list[ClassificationEvent] = []

    def log_event(self, event: ClassificationEvent) -> None:
        self.items.append(event)


@pytest.mark.parametrize("harness", ["claude-code", "codex"])
@pytest.mark.parametrize("action_text", [None, "Use the explicit correction."])
def test_stop_batch_reason_renders_local_correction_in_hook_and_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    action_text: str | None,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TEST_BATCH_FAULT_KEY", "local-test-key")
    (tmp_path / ".git").mkdir()
    rules = tmp_path / ".vaudeville" / "rules"
    rules.mkdir(parents=True)
    action = "block" if action_text is None else {"action": "block", "text": action_text}
    (rules / "first.yaml").write_text(
        "name: first\nevent: Stop\ntype: decide\ntier: block\n"
        "model: typesafe:jev-1.14.0\nprompt: Was the requested check skipped?\n"
        "outcomes: [bad, good]\nreasons: {skipped: Run the requested check.}\n"
        f'"on": {json.dumps({"bad": action})}\n'
    )
    (rules / "second.yaml").write_text(
        "name: second\nevent: Stop\ntype: decide\ntier: block\n"
        "model: typesafe:jev-1.14.0\nprompt: Is another error present?\n"
        "outcomes: [bad, good]\n"
        '"on": {bad: block}\n'
    )
    requests: list[dict[str, Any]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return httpx2.Response(
            200,
            json={
                "model": "jev-1.14.0",
                "usage": {"input_tokens": 1, "output_tokens": 1},
                "answers": {
                    "rule_0": _answer("bad"),
                    "rule_0_reason": {
                        "type": "choice",
                        "choice": "skipped",
                        "confidence": 0.9,
                        "probabilities": {"skipped": 0.9},
                    },
                    "rule_1": _answer("good"),
                },
            },
        )

    monkeypatch.setattr(
        stop_judge,
        "TypeSafeClient",
        partial(TypeSafeClient, transport=httpx2.MockTransport(respond)),
    )
    config = UserConfig.model_validate(
        {
            "stop_judge": {
                "projects": [
                    {**_project(tmp_path).model_dump(), "batch_rules": ["first", "second"]}
                ]
            }
        }
    )
    events = _Events()
    payload = {"cwd": str(tmp_path), "session_id": f"reason-{harness}-{action_text}"}
    handle_hook_request(
        {
            "harness": harness,
            "payload": payload
            | {"hook_event_name": "UserPromptSubmit", "prompt": "Run the check."},
        },
        config=config,
        event_logger=events,  # type: ignore[arg-type]
    )
    reply = handle_hook_request(
        {
            "harness": harness,
            "payload": payload
            | {"hook_event_name": "Stop", "last_assistant_message": "I did not run it."},
        },
        config=config,
        event_logger=events,  # type: ignore[arg-type]
    )
    assert len(requests) == 1
    assert list(requests[0]["questions"]) == ["rule_0", "rule_0_reason", "rule_1"]
    assert "Run the requested check." not in json.dumps(requests)
    assert "Use the explicit correction." not in json.dumps(requests)
    assert reply["exit_code"] == 0
    assert json.loads(str(reply["stdout"])) == {
        "decision": "block",
        "reason": action_text or "Run the requested check.",
    }
    first = next(event for event in events.items if event.rule == "first")
    assert first.reason == "skipped"
    assert first.verdict == "bad"
    assert first.action == "block"


@pytest.mark.parametrize(
    ("reason_choice", "expected"),
    [("foreign", None), ("no_reason", "no_reason"), ("no_reason_", None)],
)
def test_decide_stop_batch_maps_only_own_reason_and_avoids_missing_label_collision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reason_choice: str,
    expected: str | None,
) -> None:
    requests: list[dict[str, Any]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return httpx2.Response(
            200,
            json={
                "model": "jev-1.14.0",
                "usage": {"input_tokens": 1, "output_tokens": 1},
                "answers": {
                    "rule_0": _answer("bad"),
                    "rule_0_reason": {**_answer("bad"), "choice": reason_choice},
                    "rule_1": _answer("good"),
                },
            },
        )

    monkeypatch.setenv("TEST_BATCH_FAULT_KEY", "local-test-key")
    monkeypatch.setattr(
        stop_judge,
        "TypeSafeClient",
        partial(TypeSafeClient, transport=httpx2.MockTransport(respond)),
    )
    rules = _rules()
    rules[0].reasons = {"no_reason": "Local correction", "skipped": "Other local correction"}
    rules[1].reasons = {"foreign": "Different rule's correction"}
    result = stop_judge.decide_stop_batch(_project(tmp_path), '{"final":"answer"}', rules)
    assert result["first"].reason == expected
    assert list(requests[0]["questions"]) == ["rule_0", "rule_0_reason", "rule_1", "rule_1_reason"]
    assert list(requests[0]["questions"]["rule_0_reason"]["criteria"]) == [
        "no_reason",
        "skipped",
        "no_reason_",
    ]
    assert "Local correction" not in json.dumps(requests)
    assert "Different rule's correction" not in json.dumps(requests)
