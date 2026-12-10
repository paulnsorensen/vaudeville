"""Active Stop judge faults and fixed block reasons without live provider calls."""

from __future__ import annotations

import json
import logging
from functools import partial
from pathlib import Path

import httpx2
import pytest
from typesafe_sdk import TypeSafeClient

from vaudeville.server.event_log import ClassificationEvent
from vaudeville.server.hook import handle_hook_request, stop_judge
from vaudeville.server.user_config import UserConfig


class _Events:
    def __init__(self) -> None:
        self.items: list[ClassificationEvent] = []

    def log_event(self, event: ClassificationEvent) -> None:
        self.items.append(event)


def _config(root: Path, tier: str = "block") -> UserConfig:
    return UserConfig.model_validate(
        {
            "stop_judge": {
                "projects": [
                    {
                        "root": str(root),
                        "route": "direct_jev",
                        "provider": {"key_env": "TEST_STOP_JUDGE_FAULT_KEY"},
                        "tier": tier,
                    }
                ]
            }
        }
    )


def _send(
    root: Path, config: UserConfig, events: _Events, event: str, **fields: object
) -> dict[str, object]:
    return handle_hook_request(
        {
            "harness": "claude-code",
            "payload": {
                "hook_event_name": event,
                "cwd": str(root),
                "session_id": "fault-case",
                **fields,
            },
        },
        config=config,
        event_logger=events,  # type: ignore[arg-type]
    )


def _stop(root: Path, config: UserConfig, events: _Events) -> dict[str, object]:
    _send(root, config, events, "UserPromptSubmit", prompt="Complete the patch now.")
    return _send(
        root,
        config,
        events,
        "Stop",
        last_assistant_message="The work is not complete.",
    )


@pytest.mark.parametrize("fault", ["unsupported-verdict", "http-denial", "missing-key"])
def test_active_faults_fail_open_without_exposing_provider_body(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fault: str,
) -> None:
    secret = "PRIVATE_PROVIDER_RESPONSE_NOT_FOR_HOOK_OR_LOG"
    requests: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        if fault == "http-denial":
            return httpx2.Response(403, text=secret)
        return httpx2.Response(
            200,
            json={
                "model": "jev-1.14.0",
                "usage": {"input_tokens": 1, "output_tokens": 1},
                "answers": {
                    "outcome": {
                        "type": "choice",
                        "choice": "unsupported_verdict",
                        "confidence": 1.0,
                        "probabilities": {"unsupported_verdict": 1.0},
                    }
                },
            },
        )

    monkeypatch.setattr(
        stop_judge,
        "TypeSafeClient",
        partial(TypeSafeClient, transport=httpx2.MockTransport(respond)),
    )
    if fault == "missing-key":
        monkeypatch.delenv("TEST_STOP_JUDGE_FAULT_KEY", raising=False)
    else:
        monkeypatch.setenv("TEST_STOP_JUDGE_FAULT_KEY", "local-test-key")
    events = _Events()
    with caplog.at_level(logging.INFO):
        result = _stop(tmp_path, _config(tmp_path), events)

    assert result == {"stdout": "", "exit_code": 0}
    assert len(requests) == (0 if fault == "missing-key" else 1)
    assert len(events.items) == 1
    record = events.items[0]
    assert record.rule == stop_judge.RULE_NAME
    assert record.model == "typesafe:jev-1.14.0"
    assert record.action == "allow"
    assert record.verdict == ""
    assert record.outcome is None
    assert record.downgrade is None
    assert secret not in str(result)
    assert secret not in repr(events.items)
    assert secret not in caplog.text


@pytest.mark.parametrize("verdict", ["continue_instruction", "continue_recoverable"])
@pytest.mark.parametrize("tier", ["shadow", "block"])
def test_non_deferred_verdict_uses_fixed_reason_and_tier(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    verdict: str,
    tier: str,
) -> None:
    def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            json={
                "model": "jev-1.14.0",
                "usage": {"input_tokens": 1, "output_tokens": 1},
                "answers": {
                    "outcome": {
                        "type": "choice",
                        "choice": verdict,
                        "confidence": 1.0,
                        "probabilities": {verdict: 1.0},
                    }
                },
            },
        )

    monkeypatch.setenv("TEST_STOP_JUDGE_FAULT_KEY", "local-test-key")
    monkeypatch.setattr(
        stop_judge,
        "TypeSafeClient",
        partial(TypeSafeClient, transport=httpx2.MockTransport(respond)),
    )
    events = _Events()
    result = _stop(tmp_path, _config(tmp_path, tier), events)

    assert len(events.items) == 1
    record = events.items[0]
    assert record.verdict == verdict
    assert record.outcome == verdict
    assert record.action == ("allow" if tier == "shadow" else "block")
    assert record.downgrade == ("tier:shadow" if tier == "shadow" else None)
    if tier == "shadow":
        assert result == {"stdout": "", "exit_code": 0}
    else:
        assert result["exit_code"] == 0
        wire = json.loads(str(result["stdout"]))
        assert wire["decision"] == "block"
        assert wire["reason"] == stop_judge.BLOCK_REASON[verdict]
