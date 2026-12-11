#!/usr/bin/env bash
# Run ready plugin environments directly. Use uv when the environment is missing
# or uses an unsupported Python version. Keep hook failures fail-open.
set -euo pipefail

PLUGIN_ROOT="${CLAUDE_PLUGIN_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}"

if [ -n "${CLAUDE_PLUGIN_DATA:-}" ]; then
  export UV_PROJECT_ENVIRONMENT="${CLAUDE_PLUGIN_DATA}/venv"
fi

VENV="${UV_PROJECT_ENVIRONMENT:-${PLUGIN_ROOT}/.venv}"
if [[ "${VENV}" != /* ]]; then
  VENV="${PLUGIN_ROOT}/${VENV}"
  export UV_PROJECT_ENVIRONMENT="${VENV}"
fi

PYTHON="${VENV}/bin/python"
if [ -x "${PYTHON}" ]; then
  if "${PYTHON}" -I -S "${PLUGIN_ROOT}/hooks/runner.py" --_direct-launch "$@"; then
    exit 0
  else
    status=$?
    # Only a pre-read bootstrap failure can request the uv fallback.
    if [ "${status}" -ne 125 ] && [ "${status}" -ne 126 ] && [ "${status}" -ne 127 ]; then
      exit 0
    fi
  fi
fi

# uv or an unusable environment must not block either harness.
command -v uv >/dev/null 2>&1 || exit 0
uv run --project "${PLUGIN_ROOT}" python "${PLUGIN_ROOT}/hooks/runner.py" "$@" || exit 0
