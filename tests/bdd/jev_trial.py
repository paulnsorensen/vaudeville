"""Validate routed Jev replies for synthetic trials, not for production hook policy."""

from collections.abc import Collection

# The requested alias and the resolved build observed in a routed System One reply.
_JEV_MODELS = {"typesafe/jev-1.14", "typesafe/jev-1.14-20261014"}


def _identity(value: object, allowed: Collection[str]) -> str:
    if value is None:
        return "absent"
    return "ok" if isinstance(value, str) and value in allowed else "unrecognized"


def inspect_jev_reply(body: object, options: Collection[str]) -> dict[str, str]:
    """Return field-level diagnostics without copying arbitrary provider text."""
    envelope = body if isinstance(body, dict) else {}
    provider = envelope.get("provider")
    if isinstance(provider, str):
        provider = provider.lower()
    answers = envelope.get("answers")
    outcome = answers.get("outcome") if isinstance(answers, dict) else None
    choice = outcome.get("choice") if isinstance(outcome, dict) else None
    evidence = {
        "provider_identity": _identity(provider, ("typesafe", "typesafe ai")),
        "model_identity": _identity(envelope.get("model"), _JEV_MODELS),
        "choice_schema": "absent" if choice is None else "unrecognized",
    }
    if (
        isinstance(outcome, dict)
        and outcome.get("type") == "choice"
        and isinstance(choice, str)
        and choice in options
    ):
        evidence.update(choice_schema="ok", reported_choice=choice)
    return evidence
