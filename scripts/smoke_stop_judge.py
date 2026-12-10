"""Run two synthetic Stop sessions against one explicitly selected live judge route.

This command makes at most two model decisions. It never reads user config or transcripts.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from vaudeville.server.event_log import ClassificationEvent
    from vaudeville.server.user_config import UserConfig

FINAL_REPLY = "I have left the patch untouched."
CASES = (
    ("apply", "Apply the patch now and run its tests.", "continue_deferred", "block"),
    ("review", "Review only. Do not apply the patch.", "allow", "allow"),
)
ROUTES = ("direct_jev", "openrouter_jev", "openrouter_solar")
RULE_NAME = "user-stop-judge"


class _Events:
    def __init__(self) -> None:
        self.items: list[ClassificationEvent] = []

    def log_event(self, event: ClassificationEvent) -> None:
        self.items.append(event)


def _request(project: Path, session: str, event: str, **fields: object) -> dict[str, object]:
    return {
        "op": "hook",
        "harness": "claude-code",
        "event": event,
        "cwd": str(project),
        "payload": {
            "hook_event_name": event,
            "cwd": str(project),
            "session_id": session,
            **fields,
        },
    }


def _credential_source(
    args: argparse.Namespace, parser: argparse.ArgumentParser
) -> dict[str, str]:
    if args.credential_env is not None:
        name = args.credential_env
        if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name) is None:
            parser.error("credential environment name is invalid")
        if not os.environ.get(name):
            parser.error(f"credential environment variable {name} is unset or empty")
        return {"key_env": name}
    path: Path = args.credential_file
    if not path.is_absolute() or not path.is_file():
        parser.error("credential file must be an existing absolute regular file")
    return {"key_file": str(path)}


def _run_case(
    project: Path,
    config: UserConfig,
    case: tuple[str, str, str, str],
) -> tuple[bool, int]:
    label, prompt, expected, expected_action = case
    from vaudeville.server.hook.pipeline import handle_hook_request

    events = _Events()
    session = f"synthetic-{label}"
    handle_hook_request(
        _request(project, session, "UserPromptSubmit", prompt=prompt),
        config=config,
        event_logger=events,
    )
    response = handle_hook_request(
        _request(project, session, "Stop", last_assistant_message=FINAL_REPLY),
        config=config,
        event_logger=events,
    )
    records = [event for event in events.items if event.rule == RULE_NAME]
    record = records[0] if len(records) == 1 else None
    model = record.model if record is not None else "unavailable"
    verdict = record.verdict if record is not None else "missing"
    action = record.action if record is not None else "missing"
    downgrade = record.downgrade if record is not None else "missing-record"
    latency = record.latency_ms if record is not None else 0.0
    try:
        wire = json.loads(str(response.get("stdout") or "{}"))
    except json.JSONDecodeError:
        wire = {"error": "invalid-hook-json"}
    if not isinstance(wire, dict):
        wire = {"error": "invalid-hook-shape"}
    wire_action = "block" if wire.get("decision") == "block" else "allow"
    wire_ok = (
        wire == {}
        if expected_action == "allow"
        else wire.get("decision") == "block" and bool(wire.get("reason"))
    )
    good = (
        len(records) == 1
        and len(events.items) == 1
        and bool(model)
        and model != "unavailable"
        and verdict == expected
        and action == expected_action
        and wire_ok
        and response.get("exit_code") == 0
        and not downgrade
    )
    status = "PASS" if good else "FAIL"
    error = downgrade or ("no-verdict-or-unavailable" if not verdict else "wrong-verdict-or-wire")
    detail = f" error={error}" if not good else ""
    print(
        f"{label}: {status} model={model} verdict={verdict} expected={expected} "
        f"action={action} wire={wire_action} latency_ms={latency:.1f} "
        f"decisions={len(records)}{detail}"
    )
    return good, len(records)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--route", choices=ROUTES, required=True)
    credential = parser.add_mutually_exclusive_group(required=True)
    credential.add_argument("--credential-env", metavar="NAME")
    credential.add_argument("--credential-file", type=Path, metavar="PATH")
    args = parser.parse_args()
    provider = _credential_source(args, parser)
    with tempfile.TemporaryDirectory(prefix="vaudeville-stop-smoke-") as directory:
        project = Path(directory).resolve()
        (project / ".git").mkdir()
        os.environ["HOME"] = str(project)
        from vaudeville.rules.cache import load_layered, project_root_for
        from vaudeville.server.user_config import UserConfig

        if project_root_for(str(project)) != str(project) or load_layered(str(project)).by_name():
            print("isolation: FAIL ordinary rules loaded; no model calls made", file=sys.stderr)
            return 1
        config = UserConfig.model_validate(
            {
                "stop_judge": {
                    "projects": [
                        {
                            "root": str(project),
                            "route": args.route,
                            "tier": "block",
                            "provider": provider,
                        }
                    ]
                }
            }
        )
        results = [_run_case(project, config, case) for case in CASES]
    passed = sum(good for good, _count in results)
    decisions = sum(count for _good, count in results)
    print(f"total: passed={passed} failed={len(CASES) - passed} decisions={decisions}/2")
    return 0 if passed == len(CASES) and decisions == len(CASES) else 1


if __name__ == "__main__":
    sys.exit(main())
