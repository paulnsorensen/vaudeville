"""The hook decide pipeline: `handle_hook_request` (AC-5, AC-6, AC-16, AC-17, AC-21, AC-26).

Loads rules for the request `cwd`, filters by event and `matcher`, runs
decide agents, maps outcomes through `on:` under the tier ceiling, merges
actions by precedence, invokes the effects, renders through the adapter,
and appends a decision record per evaluated rule to the event log.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import TypeVar

from vaudeville.core import prepare_text, truncate_for_event
from vaudeville.core.protocol import GENERIC_ALLOW
from vaudeville.rules import (
    Action,
    ActionName,
    DecideRule,
    RewriteRule,
    RuleSet,
)
from vaudeville.rules.cache import load_layered, project_root_for
from vaudeville.server.agents import DecideResult
from vaudeville.server.agents import decide as default_decide
from vaudeville.server.agents import rewrite as run_rewrite
from vaudeville.server.effects import (
    EscalateResult,
    apply_rewrite,
    escalate_result,
    get_path,
    rewrite_or_feedback,
    run_named_command,
    with_origin_label,
)
from vaudeville.server.event_log import ClassificationEvent, EventLogger
from vaudeville.server.harness import (
    Adapter,
    HookEvent,
    Outcome,
    RenderResult,
    get_adapter,
)
from vaudeville.server.user_config import UserConfig, load_user_config
from vaudeville.verify import invocation

from .obligations import ObligationTracker
from .precedence import EvaluatedAction, merge
from .stop_judge import (
    BLOCK_REASON,
    clear_session,
    context_for,
    decide_stop_batch,
    decide_stop_judge,
    make_rule,
    route_request,
    selected_project,
)
from .tier import apply_tier_ceiling

logger = logging.getLogger(__name__)
_obligations = ObligationTracker()

# `escalate` is a one-hop, bounded operation; `run` is fire-and-forget.
DEFAULT_ESCALATE_DEADLINE_SECONDS = 3.0
RUN_COMMAND_TIMEOUT_SECONDS = 5.0
DEFAULT_REQUEST_DEADLINE_SECONDS = 6.0

# Actions whose decision record is complete at evaluate time: never a
# precedence-merge primary or an add-context concatenation, so nothing
# downstream can add a second row for the same rule (F24).
_NO_DEFER = frozenset({"run", "allow", "log"})

# `stop_hook_active` marks the Stop event that follows a block. A second
# block would loop forever, so the tier ceiling caps it to `warn`.
_STOP_EVENTS = frozenset({"Stop", "SubagentStop"})
_STOP_LOOP_GUARD = "stop-hook-active"

# The rewrite source key for an event with no tool input.
_EVENT_TEXT_KEY = "event.text"

DecideFn = Callable[[DecideRule, UserConfig, str], DecideResult]

# Successful decide results this request, keyed by `(rule.name, event.text)`.
_DecideMemo = dict[tuple[str, str], tuple[EscalateResult[DecideResult], float]]

_TargetT = TypeVar("_TargetT", DecideRule, RewriteRule)


def handle_hook_request(
    request: Mapping[str, object],
    *,
    config: UserConfig | None = None,
    event_logger: EventLogger | None = None,
    decide_fn: DecideFn | None = None,
    clock: Callable[[], float] | None = None,
    deadline_seconds: float = DEFAULT_REQUEST_DEADLINE_SECONDS,
) -> dict[str, object]:
    """Answer `{op, harness, event, cwd, payload}` with `{stdout, exit_code}`.

    Fails open (allow, exit 0) on any exception, an unknown harness, or a
    handler error, per the invariant that the hook never blocks a session
    on an internal fault. `deadline_seconds` bounds the whole request; every
    `decide_fn` call runs through `escalate` with the remaining budget, and
    an expired budget fails open with a `decide-timeout` downgrade record.
    """
    harness_name = str(request.get("harness", ""))
    adapter = get_adapter(harness_name)
    if adapter is None:
        return dict(GENERIC_ALLOW)
    try:
        return _run_pipeline(
            request,
            adapter=adapter,
            config=config if config is not None else load_user_config(),
            event_logger=event_logger,
            decide_fn=decide_fn if decide_fn is not None else default_decide,
            clock=clock if clock is not None else time.monotonic,
            deadline_seconds=deadline_seconds,
        )
    except Exception:
        logger.exception("hook pipeline raised; allowing")
        return _to_wire(adapter.render_allow())


def _remaining_budget(
    clock: Callable[[], float], start_time: float, deadline_seconds: float
) -> float:
    return max(0.0, deadline_seconds - (clock() - start_time))


def _to_wire(rendered: RenderResult) -> dict[str, object]:
    """Strip the render's own `downgrades` before it reaches the wire."""
    return {"stdout": rendered["stdout"], "exit_code": rendered["exit_code"]}


def _run_pipeline(
    request: Mapping[str, object],
    *,
    adapter: Adapter,
    config: UserConfig,
    event_logger: EventLogger | None,
    decide_fn: DecideFn,
    clock: Callable[[], float],
    deadline_seconds: float,
) -> dict[str, object]:
    start_time = clock()
    payload = request.get("payload")
    raw = payload if isinstance(payload, Mapping) else {}
    event: HookEvent = adapter.normalize(raw)
    try:
        pending = _obligations.observe(event, config.prototype_verification)
    except Exception:
        # The experimental gate fails open and does not skip the rules below.
        logger.exception("verification obligation tracking raised; ignoring")
        pending = False
    if event.awaiting_background:
        # Rules evaluate the stop that follows the last background completion.
        return _to_wire(adapter.render_allow())
    text = truncate_for_event(prepare_text(event.text, event.event), event.event)
    event = event.model_copy(update={"text": text})
    stop_project = selected_project(config, event)
    if stop_project is None or stop_project.batch_rules == []:
        clear_session(event)
    stop_context = (
        context_for(event, stop_project)
        if stop_project is not None and stop_project.batch_rules != []
        else None
    )

    ruleset: RuleSet = load_layered(project_root_for(event.cwd) if event.cwd else None)
    all_by_name = ruleset.by_name()
    by_name = all_by_name
    batch_names = (
        set(stop_project.batch_rules)
        if (
            event.event == "Stop"
            and stop_project is not None
            and stop_project.batch_rules is not None
        )
        else set()
    )
    if batch_names:
        by_name = {name: rule for name, rule in by_name.items() if name not in batch_names}
    matching = [
        rule
        for rule in ruleset.for_event(event.event)
        if isinstance(rule, DecideRule)
        and _matcher_matches(rule.matcher, event.tool_name)
        and (rule.when is None or pending)
    ]

    evaluated: list[EvaluatedAction] = []
    if pending and config.prototype_verification is not None:
        tier = config.prototype_verification.tier
        if tier != "disabled":
            action_name, downgrade = apply_tier_ceiling("block", tier)
            if action_name == "block" and _is_stop_loop(event):
                action_name, downgrade = "warn", _STOP_LOOP_GUARD
            obligation = EvaluatedAction(
                rule_name="prototype-verification",
                action_name=action_name,
                message=_obligation_message(config.prototype_verification.commands),
                downgrade=downgrade,
                verdict="pending",
                outcome="pending",
                tier=tier,
            )
            evaluated.append(obligation)
            if action_name in _NO_DEFER:
                _log_evaluated(event_logger, obligation, downgrade=downgrade)
    event_json = json.dumps(dict(raw))
    decide_memo: _DecideMemo = {}

    for rule in matching:
        if rule.name in batch_names or rule.tier == "disabled":
            continue
        action = _evaluate_rule(
            rule,
            by_name=by_name,
            event=event,
            config=config,
            decide_fn=decide_fn,
            clock=clock,
            logger_fn=event_logger,
            prompt_chars=len(event.text),
            start_time=start_time,
            deadline_seconds=deadline_seconds,
            decide_memo=decide_memo,
        )
        if action is not None:
            evaluated.append(action)

    if stop_project is not None and stop_project.batch_rules is not None:
        batch_rules: list[DecideRule] = []
        for name in stop_project.batch_rules:
            candidate = all_by_name.get(name)
            if (
                isinstance(candidate, DecideRule)
                and candidate in matching
                and _batch_eligible(candidate)
            ):
                batch_rules.append(candidate)
        if stop_context is not None and batch_rules:
            batch_start = clock()
            batch_result = escalate_result(
                lambda: decide_stop_batch(stop_project, stop_context, batch_rules),
                deadline=_remaining_budget(clock, start_time, deadline_seconds),
                rule_name="stop-batch",
            )
            batch_latency_ms = (clock() - batch_start) * 1000
            batch_answers = batch_result.value or {}
            batch_model = route_request(stop_project)[0]
            judge_event = event.model_copy(update={"text": stop_context})
            for rule in batch_rules:
                action = _evaluate_rule(
                    rule,
                    by_name={},
                    event=judge_event,
                    config=config,
                    decide_fn=decide_fn,
                    clock=clock,
                    logger_fn=event_logger,
                    prompt_chars=len(stop_context),
                    start_time=start_time,
                    deadline_seconds=deadline_seconds,
                    decide_memo={},
                    project_tier=stop_project.tier,
                    model_name_override=batch_model,
                    precomputed=(
                        EscalateResult(
                            value=(
                                batch_answers.get(rule.name, DecideResult(outcome=None))
                                if batch_result.value is not None
                                else None
                            ),
                            timed_out=batch_result.timed_out,
                            error=batch_result.error,
                        ),
                        batch_latency_ms,
                    ),
                )
                if action is not None:
                    evaluated.append(action)
    elif stop_context is not None and stop_project is not None:
        judge_rule = make_rule(stop_project)
        judge_event = event.model_copy(update={"text": stop_context})
        judge_config = UserConfig(providers={"typesafe": stop_project.provider})
        judge_decide_fn: DecideFn = decide_fn
        if decide_fn is default_decide:

            def judge_decide_fn(
                _rule: DecideRule, _config: UserConfig, value: str
            ) -> DecideResult:
                return decide_stop_judge(stop_project, value)

        action = _evaluate_rule(
            judge_rule,
            by_name={judge_rule.name: judge_rule},
            event=judge_event,
            config=judge_config,
            decide_fn=judge_decide_fn,
            clock=clock,
            logger_fn=event_logger,
            prompt_chars=len(stop_context),
            start_time=start_time,
            deadline_seconds=deadline_seconds,
            decide_memo={},
        )
        if action is not None:
            if action.verdict in BLOCK_REASON:
                action = replace(action, message=BLOCK_REASON[action.verdict])
            evaluated.append(action)

    result = merge(evaluated)

    for dropped_action, reason in result.dropped:
        _log_dropped(event_logger, dropped_action, reason)

    for run_action in result.run_actions:
        if run_action.command:
            run_named_command(
                run_action.command,
                config,
                event_json,
                timeout=RUN_COMMAND_TIMEOUT_SECONDS,
            )

    if result.primary is None:
        return _to_wire(adapter.render_allow())

    # The rendered action is already resolved; it carries no rule parameter.
    outcome = Outcome(
        action=Action.model_construct(action=result.primary.action_name),
        message=result.primary.message,
        rule=result.primary.rule_name,
        event=event.event,
        updated_input=result.primary.updated_input,
        context=result.context,
    )
    rendered: RenderResult = adapter.render(outcome)
    context_drops = [
        d
        for d in rendered["downgrades"]
        if d.get("from") == "add-context" and d.get("to") == "dropped"
    ]
    primary_downgrades = [d for d in rendered["downgrades"] if d not in context_drops]
    _log_evaluated(
        event_logger,
        result.primary,
        downgrade=_merge_downgrade(result.primary.downgrade, primary_downgrades),
    )
    for item in result.context_items:
        _log_evaluated(
            event_logger,
            item,
            downgrade=_merge_downgrade(item.downgrade, context_drops),
        )
    return _to_wire(rendered)


def _obligation_message(commands: list[str]) -> str:
    """Give the host an exact invocation that can report the check's exit status."""
    listed = ", ".join(f"`{invocation(command)}`" for command in commands)
    return f"Verify the latest edit. Run one of these exact commands: {listed}"


_BATCH_ACTIONS = frozenset({"allow", "log", "warn", "block", "feedback"})
_BATCH_MODELS = frozenset({"typesafe:jev-1.14.0", "typesafe:typesafe/jev-1.14"})


def _batch_eligible(rule: DecideRule) -> bool:
    """Only classification actions may consume enriched Stop context."""
    actions = [action.action for action in rule.on.values()]
    if rule.unsure is not None:
        actions.append(rule.unsure.action.action)
    return (
        rule.event == "Stop"
        and rule.tier != "disabled"
        and rule.model in _BATCH_MODELS
        and all(action in _BATCH_ACTIONS for action in actions)
    )


def _is_stop_loop(event: HookEvent) -> bool:
    """True when a Stop hook already forced this turn to continue."""
    return event.stop_hook_active and event.event in _STOP_EVENTS


def _matcher_matches(matcher: str | None, tool_name: str | None) -> bool:
    if matcher is None:
        return True
    return tool_name in matcher.split("|")


def _evaluate_rule(
    rule: DecideRule,
    *,
    by_name: dict[str, DecideRule | RewriteRule],
    event: HookEvent,
    config: UserConfig,
    decide_fn: DecideFn,
    clock: Callable[[], float],
    logger_fn: EventLogger | None,
    prompt_chars: int,
    start_time: float,
    deadline_seconds: float,
    decide_memo: _DecideMemo,
    project_tier: str | None = None,
    model_name_override: str | None = None,
    precomputed: tuple[EscalateResult[DecideResult], float] | None = None,
) -> EvaluatedAction | None:
    model_name = model_name_override or rule.model or config.default_model

    if not event.text:
        _log_decision(
            logger_fn,
            rule,
            DecideResult(outcome=None),
            "allow",
            None,
            0.0,
            model_name,
            prompt_chars,
        )
        return None

    decide_outcome, latency_ms = precomputed or _memoised_decide(
        rule,
        event.text,
        config=config,
        decide_fn=decide_fn,
        clock=clock,
        deadline=lambda: _remaining_budget(clock, start_time, deadline_seconds),
        decide_memo=decide_memo,
    )

    if decide_outcome.value is None:
        decide_downgrade = "decide-error" if decide_outcome.error is not None else "decide-timeout"
        _log_decision(
            logger_fn,
            rule,
            DecideResult(outcome=None),
            "allow",
            decide_downgrade,
            latency_ms,
            model_name,
            prompt_chars,
        )
        return None
    result = decide_outcome.value

    if result.outcome is None:
        _log_decision(logger_fn, rule, result, "allow", None, latency_ms, model_name, prompt_chars)
        return None

    action_obj = rule.on.get(result.outcome)
    action_name: ActionName = action_obj.action if action_obj is not None else "allow"
    message = _message_for(rule, result, action_name)

    gated = _apply_unsure_gate(rule, result, action_obj, action_name, message)
    action_obj = gated.action_obj
    action_name = gated.action_name
    message = gated.message
    unsure = gated.unsure
    unsure_below = gated.unsure_below
    confidence_missing = gated.confidence_missing
    if (
        project_tier is not None
        and action_name in {"warn", "block", "feedback"}
        and action_obj is not None
        and action_obj.text
    ):
        message = action_obj.text

    updated_input: dict[str, object] | None = None
    context_text: str | None = None
    command: str | None = None

    dispatch_rule = rule
    escalate_ceiling_reason: str | None = None
    if action_name == "escalate":
        remaining = _remaining_budget(clock, start_time, deadline_seconds)
        (
            action_name,
            message,
            escalate_target,
            escalate_action,
            escalate_ceiling_reason,
        ) = _do_escalate(
            rule,
            action_obj,
            by_name,
            event,
            config,
            decide_fn,
            remaining,
            decide_memo,
            clock,
        )
        if escalate_target is not None:
            dispatch_rule = escalate_target
            action_obj = escalate_action
        if action_name == "escalate":
            # Escalation is one hop: a nested escalate resolves to allow. The
            # tier ceiling kept `escalate`, so it set no reason to join.
            action_name, message = "allow", ""
            escalate_ceiling_reason = "escalate:one-hop"

    if action_name == "feedback":
        message = with_origin_label(dispatch_rule.name, message)

    rewrite_downgrade: str | None = None
    if action_name == "rewrite":
        action_name, message, updated_input, rewrite_downgrade = _do_rewrite(
            dispatch_rule,
            action_obj,
            by_name,
            event,
            config,
            logger_fn,
            clock=clock,
            start_time=start_time,
            deadline_seconds=deadline_seconds,
        )
    elif action_name == "add-context":
        context_text = action_obj.text if action_obj is not None else None
        context_text = context_text or message
    elif action_name == "run":
        command = action_obj.command if action_obj is not None else None

    effective_name, downgrade = apply_tier_ceiling(action_name, rule.tier)
    if project_tier == "shadow":
        effective_name, project_downgrade = apply_tier_ceiling(effective_name, "shadow")
        if project_downgrade:
            downgrade = ";".join(filter(None, (downgrade, "stop-judge-tier:shadow")))
    if effective_name == "block" and _is_stop_loop(event):
        effective_name = "warn"
        downgrade = _STOP_LOOP_GUARD
    extra_downgrades = [d for d in (escalate_ceiling_reason, rewrite_downgrade) if d]
    if extra_downgrades:
        downgrade = (
            f"{';'.join(extra_downgrades)};{downgrade}"
            if downgrade
            else ";".join(extra_downgrades)
        )

    item = EvaluatedAction(
        rule_name=rule.name,
        action_name=effective_name,
        message=message,
        context_text=context_text,
        updated_input=updated_input,
        command=command,
        downgrade=downgrade,
        unsure=unsure,
        unsure_below=unsure_below,
        confidence_missing=confidence_missing,
        verdict=result.outcome or "",
        confidence=result.confidence,
        latency_ms=latency_ms,
        reason=result.reason or "",
        tier=rule.tier,
        outcome=result.outcome,
        model=model_name,
        prompt_chars=prompt_chars,
    )
    if effective_name in _NO_DEFER:
        _log_evaluated(logger_fn, item, downgrade=downgrade)

    return item


@dataclass(frozen=True)
class _UnsureOutcome:
    """Result of `_apply_unsure_gate`: the action to dispatch and its gate flags."""

    action_obj: Action | None
    action_name: ActionName
    message: str
    unsure: bool = False
    unsure_below: float | None = None
    confidence_missing: bool = False


def _apply_unsure_gate(
    rule: DecideRule,
    result: DecideResult,
    action_obj: Action | None,
    action_name: ActionName,
    message: str,
) -> _UnsureOutcome:
    """Substitute `unsure.action` for the `on:` action under low confidence.

    Runs in top-level rule evaluation only (never inside `_do_escalate`,
    AC-9), before the tier ceiling and precedence merge. A None confidence
    keeps the `on:` action and reports `confidence_missing` (AC-8); a
    confidence at or above `below` also keeps the `on:` action (AC-7).
    """
    gate = rule.unsure
    if gate is None:
        return _UnsureOutcome(action_obj, action_name, message)

    confidence = result.confidence
    if confidence is None:
        return _UnsureOutcome(action_obj, action_name, message, confidence_missing=True)

    in_filter = gate.outcomes is None or result.outcome in gate.outcomes
    if not (in_filter and confidence < gate.below):
        return _UnsureOutcome(action_obj, action_name, message)

    gated_action_name: ActionName = gate.action.action
    gated_message = _message_for(rule, result, gated_action_name)
    return _UnsureOutcome(
        gate.action, gated_action_name, gated_message, unsure=True, unsure_below=gate.below
    )


def _message_for(rule: DecideRule, result: DecideResult, action_name: ActionName) -> str:
    if action_name in ("warn", "block") and rule.reasons:
        if result.reason and result.reason in rule.reasons:
            return rule.reasons[result.reason]
        return result.outcome or action_name
    return result.reason or result.outcome or ""


def _do_escalate(
    rule: DecideRule,
    action_obj: Action | None,
    by_name: dict[str, DecideRule | RewriteRule],
    event: HookEvent,
    config: UserConfig,
    decide_fn: DecideFn,
    remaining_budget: float,
    decide_memo: _DecideMemo,
    clock: Callable[[], float],
) -> tuple[ActionName, str, DecideRule | None, Action | None, str | None]:
    """Run the escalate target once and resolve its own `on:` mapping.

    Returns `(action_name, message, target_rule, target_action, ceiling_reason)`;
    the caller dispatches the remaining post-escalate branches against
    `target_rule`/`target_action` so an escalated rewrite, run, or
    feedback behaves as if the target fired directly. `target_rule` is
    None when escalation resolves to a plain allow (disabled target,
    deadline expiry, or an unmapped outcome). `ceiling_reason` carries the
    target's own tier downgrade (e.g. `tier:warn`) for the caller's record.

    The target decides through `_memoised_decide`, so a rule never
    decides more than once per request and an escalation never
    double-charges the request deadline.
    """
    target = _resolve_target(action_obj, by_name, DecideRule, event, rule)
    if target is None:
        return "allow", "", None, None, None

    escalated_result, _ = _memoised_decide(
        target,
        event.text,
        config=config,
        decide_fn=decide_fn,
        clock=clock,
        deadline=lambda: min(DEFAULT_ESCALATE_DEADLINE_SECONDS, remaining_budget),
        decide_memo=decide_memo,
    )
    escalated = escalated_result.value
    if escalated is None or escalated.outcome is None:
        return "allow", "", None, None, None

    target_action = target.on.get(escalated.outcome)
    if target_action is None:
        return "allow", "", None, None, None

    action_name, reason = apply_tier_ceiling(target_action.action, target.tier)
    message = _message_for(target, escalated, action_name)
    return action_name, message, target, target_action, reason


def _memoised_decide(
    rule: DecideRule,
    text: str,
    *,
    config: UserConfig,
    decide_fn: DecideFn,
    clock: Callable[[], float],
    deadline: Callable[[], float],
    decide_memo: _DecideMemo,
) -> tuple[EscalateResult[DecideResult], float]:
    """Return `(decide_outcome, latency_ms)` for `rule`, deciding at most once.

    A result already computed this request (by the main loop or an earlier
    escalate hop) is reused with its recorded latency. `deadline` is read
    only on a cache miss. Only a successful decide (`value is not None`) is
    cached; a timeout or error is never cached, so a later turn re-runs the
    rule on its own full remaining budget instead of reusing a failure.
    """
    memo_key = (rule.name, text)
    cached = decide_memo.get(memo_key)
    if cached is not None:
        return cached
    remaining = deadline()
    start = clock()
    decide_outcome = escalate_result(
        lambda: decide_fn(rule, config, text),
        deadline=remaining,
        rule_name=rule.name,
    )
    latency_ms = (clock() - start) * 1000
    if decide_outcome.value is not None:
        decide_memo[memo_key] = (decide_outcome, latency_ms)
    return decide_outcome, latency_ms


def _resolve_target(
    action_obj: Action | None,
    by_name: dict[str, DecideRule | RewriteRule],
    expected_type: type[_TargetT],
    event: HookEvent,
    rule: DecideRule,
) -> _TargetT | None:
    """Return the live target rule `action_obj` names, or None to allow.

    None when the name does not resolve to `expected_type`, the target is
    disabled, or its event or matcher does not match the live event.
    """
    kind = "escalate" if expected_type is DecideRule else "rewrite"
    target = by_name.get(action_obj.rule) if action_obj and action_obj.rule else None
    if not isinstance(target, expected_type):
        logger.warning(
            "%s rule %r: target %r does not resolve to a %s rule; allowing",
            kind,
            rule.name,
            action_obj.rule if action_obj else None,
            "decide" if kind == "escalate" else "rewrite",
        )
        return None
    if target.tier == "disabled":
        return None
    if target.event != event.event or not _matcher_matches(target.matcher, event.tool_name):
        logger.warning(
            "%s rule %r targets %r: event/matcher mismatch against live event %r/%r; allowing",
            kind,
            rule.name,
            target.name,
            event.event,
            event.tool_name,
        )
        return None
    return target


def _do_rewrite(
    rule: DecideRule,
    action_obj: Action | None,
    by_name: dict[str, DecideRule | RewriteRule],
    event: HookEvent,
    config: UserConfig,
    logger_fn: EventLogger | None,
    *,
    clock: Callable[[], float],
    start_time: float,
    deadline_seconds: float,
) -> tuple[ActionName, str, dict[str, object] | None, str | None]:
    target = _resolve_target(action_obj, by_name, RewriteRule, event, rule)
    if target is None:
        return "allow", "", None, None

    tool_input = event.tool_input
    # An event with no tool input rewrites its own text, then downgrades to
    # feedback (AC-9); otherwise each target rewrites its own value (F16).
    sources: dict[str, str] = (
        {_EVENT_TEXT_KEY: event.text}
        if tool_input is None
        else {
            path: value
            for path in target.target
            if isinstance(value := get_path(tool_input, path), str)
        }
    )
    if not sources:
        logger.warning(
            "rewrite rule %r: no string value at target paths %r; allowing",
            target.name,
            target.target,
        )
        return "allow", "", None, None

    def _rewrite_sources() -> dict[str, str] | None:
        rewritten: dict[str, str] = {}
        for path, text in sources.items():
            output = run_rewrite(target, config, text)
            if output is None:
                return None
            rewritten[path] = output
        return rewritten

    remaining = _remaining_budget(clock, start_time, deadline_seconds)
    rewrite_outcome = escalate_result(_rewrite_sources, deadline=remaining, rule_name=target.name)
    if rewrite_outcome.value is None:
        downgrade = "rewrite-error" if rewrite_outcome.error is not None else "rewrite-timeout"
        return "allow", "", None, downgrade
    new_values = rewrite_outcome.value

    def _log(record: dict[str, object]) -> None:
        _log_rewrite_effect(rule.name, record)

    if tool_input is None:
        new_text = new_values[_EVENT_TEXT_KEY]
        rewrite_or_feedback(event, new_text, rule_name=rule.name, log=_log)
        return "feedback", with_origin_label(rule.name, new_text), None, None

    new_text = "\n".join(new_values.values())
    updated = apply_rewrite(tool_input, target.target, new_values, rule_name=rule.name, log=_log)
    action_name, reason = apply_tier_ceiling("rewrite", target.tier)
    if action_name != "rewrite":
        return action_name, new_text, None, reason
    return "rewrite", new_text, updated, None


def _log_rewrite_effect(rule_name: str, record: dict[str, object]) -> None:
    """Log a rewrite effect record without its raw tool-input values (F21).

    INFO carries the path, value lengths, and a sha256 prefix. The full
    record goes to DEBUG only when `VAUDEVILLE_DEBUG=1`, because tool input
    can hold secrets.
    """
    if os.environ.get("VAUDEVILLE_DEBUG") == "1":
        logger.debug("rewrite effect for rule %r: %r", rule_name, record)
    if "path" not in record:
        logger.info("rewrite effect for rule %r: %r", rule_name, record)
        return
    before_len, before_hash = _fingerprint(record.get("before"))
    after_len, after_hash = _fingerprint(record.get("after"))
    logger.info(
        "rewrite effect for rule %r: path=%s before_len=%d before_sha256=%s "
        "after_len=%d after_sha256=%s",
        rule_name,
        record["path"],
        before_len,
        before_hash,
        after_len,
        after_hash,
    )


def _fingerprint(value: object) -> tuple[int, str]:
    if value is None:
        return 0, "-"
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return len(text), hashlib.sha256(text.encode()).hexdigest()[:12]


def _merge_downgrade(
    primary_downgrade: str | None, render_downgrades: list[dict[str, str]]
) -> str | None:
    """Join the primary's tier downgrade with the adapter's render downgrades.

    Both survive in one `;`-joined record, primary first (F24).
    """
    rendered = ";".join(
        f"{d.get('from')}->{d.get('to')} on {d.get('event')}" for d in render_downgrades
    )
    if primary_downgrade and rendered:
        return f"{primary_downgrade};{rendered}"
    return primary_downgrade or rendered or None


def _log_evaluated(
    logger_fn: EventLogger | None,
    item: EvaluatedAction,
    *,
    downgrade: str | None,
    kind: str | None = None,
) -> None:
    """Log one rule's decision record, once, from its `EvaluatedAction` (F24)."""
    if logger_fn is None:
        return
    logger_fn.log_event(
        ClassificationEvent(
            rule=item.rule_name,
            verdict=item.verdict,
            confidence=item.confidence,
            latency_ms=item.latency_ms,
            prompt_chars=item.prompt_chars,
            reason=item.reason,
            tier=item.tier,
            outcome=item.outcome,
            action=item.action_name,
            model=item.model,
            downgrade=downgrade,
            unsure=item.unsure,
            unsure_below=item.unsure_below,
            confidence_missing=item.confidence_missing,
            kind=kind,
        )
    )


def _log_dropped(
    logger_fn: EventLogger | None,
    dropped: EvaluatedAction,
    reason: str,
) -> None:
    """Log a primary-channel action that lost the precedence merge (F20).

    Joins the precedence reason onto the item's own downgrade (e.g. a
    target tier ceiling) instead of overwriting it.
    """
    downgrade = f"{dropped.downgrade};{reason}" if dropped.downgrade else reason
    _log_evaluated(logger_fn, dropped, downgrade=downgrade, kind="dropped")


def _log_decision(
    logger_fn: EventLogger | None,
    rule: DecideRule,
    result: DecideResult,
    action_name: ActionName,
    downgrade: str | None,
    latency_ms: float,
    model_name: str | None,
    prompt_chars: int,
) -> None:
    """Log the record of a rule that resolved to no action."""
    item = EvaluatedAction(
        rule_name=rule.name,
        action_name=action_name,
        message="",
        downgrade=downgrade,
        verdict=result.outcome or "",
        confidence=result.confidence,
        latency_ms=latency_ms,
        reason=result.reason or "",
        tier=rule.tier,
        outcome=result.outcome,
        model=model_name,
        prompt_chars=prompt_chars,
    )
    _log_evaluated(logger_fn, item, downgrade=downgrade)
