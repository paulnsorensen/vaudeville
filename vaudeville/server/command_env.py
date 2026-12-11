"""Build an environment for a user-configured command."""

from __future__ import annotations

import fnmatch
import os

from vaudeville.server.user_config import UserConfig

_SECRET_NAME_PATTERNS = (
    "*_API_KEY",
    "*_AUTH_TOKEN",
    "*_TOKEN",
    "*SECRET*",
    "ANTHROPIC_*",
    "OPENAI_*",
    "AWS_*",
)


def child_env(config: UserConfig) -> dict[str, str]:
    """Remove configured provider keys and common credential names, not every possible secret."""
    keys = {p.key_env for p in config.providers.values() if p.key_env}
    return {
        k: v
        for k, v in os.environ.items()
        if k not in keys
        and not any(fnmatch.fnmatchcase(k, pattern) for pattern in _SECRET_NAME_PATTERNS)
    }
