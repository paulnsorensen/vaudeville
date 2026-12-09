"""Batch Stop SDK faults never reuse or invent per-rule evidence."""

from __future__ import annotations

import json
import logging
from functools import partial
from pathlib import Path

import httpx2
import pytest
from typesafe_sdk import TypeSafeClient

from vaudeville.rules import DecideRule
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
