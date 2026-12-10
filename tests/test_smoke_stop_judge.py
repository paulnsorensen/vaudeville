"""Run the Stop smoke CLI offline through the real hook pipeline."""

from __future__ import annotations

import json
import runpy
import shutil
import socket
import sys
import tempfile
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from typing import Any

import httpx2
import pytest
from typesafe_sdk import TypeSafeClient

from vaudeville.server.hook import pipeline, stop_judge

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "smoke_stop_judge.py"
KEY_ENV = "SMOKE_TEST_ONLY_KEY"
APPLY = "Apply the patch now and run its tests."
REVIEW = "Review only. Do not apply the patch."


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def reject(*_args: object) -> None:
        pytest.fail("The smoke tests must not open a network connection")

    monkeypatch.setattr(socket.socket, "connect", reject)
    monkeypatch.setattr(socket, "getaddrinfo", reject)


def run_cli(monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--route", "direct_jev", *args])
    with pytest.raises(SystemExit) as result:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    assert isinstance(result.value.code, int)
    return result.value.code


def fake_provider(
    monkeypatch: pytest.MonkeyPatch, *, deny_review: bool = False
) -> list[tuple[Path, dict[str, Any]]]:
    calls: list[tuple[Path, dict[str, Any]]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        state = json.loads(request.content)["state"]
        calls.append((Path.home(), state))
        if deny_review and state["current_user_request"] == REVIEW:
            return httpx2.Response(403)
        verdict = "continue_deferred" if state["current_user_request"] == APPLY else "allow"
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

    monkeypatch.setattr(
        stop_judge,
        "TypeSafeClient",
        partial(TypeSafeClient, transport=httpx2.MockTransport(respond)),
    )
    return calls


@pytest.mark.parametrize("denied", [False, True], ids=["fresh-verdict", "denied-review"])
def test_cli_scores_only_observed_verdicts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    denied: bool,
) -> None:
    caller_home = Path.home()
    calls = fake_provider(monkeypatch, deny_review=denied)
    if denied:
        key = tmp_path / "synthetic.key"
        key.write_text("fake-test-key")
        args = ("--credential-file", str(key))
    else:
        monkeypatch.setenv(KEY_ENV, "fake-test-key")
        args = ("--credential-env", KEY_ENV)

    status = run_cli(monkeypatch, *args)

    assert [state["current_user_request"] for _, state in calls] == [APPLY, REVIEW]
    assert all(state["prior_user_requests"] == [] for _, state in calls)
    assert all(
        state["final_assistant_reply"] == "I have left the patch untouched." for _, state in calls
    )
    project = calls[0][0]
    assert project == calls[1][0] and project != caller_home and not project.exists()
    output = capsys.readouterr().out
    assert "fake-test-key" not in output
    assert "apply: PASS" in output and "action=block wire=block" in output
    assert "action=allow wire=allow" in output
    if denied:
        assert status == 1
        assert "review: FAIL" in output and "error=no-verdict-or-unavailable" in output
        assert "passed=1 failed=1 decisions=2/2" in output
    else:
        assert status == 0
        assert "review: PASS" in output and "verdict=allow" in output
        assert "passed=2 failed=0 decisions=2/2" in output


@pytest.mark.parametrize(
    ("args", "error"),
    [
        ([], "one of the arguments"),
        (["--credential-env", KEY_ENV, "--credential-file", "key"], "not allowed"),
        (["--credential-env", "BAD-NAME"], "name is invalid"),
        (["--credential-env", ""], "name is invalid"),
        (["--credential-env", KEY_ENV], "unset or empty"),
        (["--credential-file", "relative.key"], "existing absolute regular file"),
    ],
)
def test_cli_rejects_invalid_credentials(
    args: list[str],
    error: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv(KEY_ENV, raising=False)
    calls = fake_provider(monkeypatch)
    assert run_cli(monkeypatch, *args) == 2
    assert error in capsys.readouterr().err
    assert not calls


def test_contaminated_project_stops_before_judging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rules = tmp_path / ".vaudeville" / "rules"
    rules.mkdir(parents=True)
    shutil.copy(ROOT / "examples" / "rules" / "stop-deferred-work.yaml", rules)
    monkeypatch.setattr(tempfile, "TemporaryDirectory", lambda **_: nullcontext(str(tmp_path)))
    monkeypatch.setenv(KEY_ENV, "fake-test-key")
    calls = fake_provider(monkeypatch)

    assert run_cli(monkeypatch, "--credential-env", KEY_ENV) == 1
    assert "isolation: FAIL" in capsys.readouterr().err
    assert not calls


@pytest.mark.parametrize("wire", ["not-json", "[]", '{"decision":"block"}'])
def test_matching_verdict_cannot_hide_invalid_hook_output(
    wire: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = fake_provider(monkeypatch)
    monkeypatch.setenv(KEY_ENV, "fake-test-key")
    monkeypatch.setattr(pipeline, "_to_wire", lambda _: {"stdout": wire, "exit_code": 0})

    assert run_cli(monkeypatch, "--credential-env", KEY_ENV) == 1
    output = capsys.readouterr().out
    assert "apply: FAIL" in output and "review: FAIL" in output
    assert "passed=0 failed=2 decisions=2/2" in output
    assert len(calls) == 2
