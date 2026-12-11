# Stateful verification prototype

Add this block to `~/.vaudeville/config` to opt in:

```yaml
prototype_verification:
  commands:
    - "pytest -q"
  tier: block
```

The default tier is `warn`. Choose `block` to request one more turn. Without this configuration, the tracker does nothing.

## What counts

1. Claude Code reports a native Edit or Write. Codex CLI reports a successful native `apply_patch`. A change inside the project makes verification pending.
2. At Stop, the reminder gives an exact shell command for each configured check. Run one from the project directory where you start the check.
3. The suggested helper runs the configured Bash command **once**, under the shell tool's normal permissions. It reads the user configuration, not project rules.
4. A zero exit produces a receipt with the exact command and actual directory. A failure returns nonzero and reports the last 2 KiB of diagnostics.
5. The daemon matches the tool call, directory, session, harness and edit generation. A passing check cannot clear an edit that arrived after it started.

Choose foreground commands that check the whole project, including from subdirectories. Shell, MCP, external and subagent edits do not arm this tracker.
A check proves its exit status, not its coverage. Neither an assistant's claim nor ordinary check output counts as proof.

Both [Claude Code](https://code.claude.com/docs/en/hooks#posttooluse) and [Codex CLI](https://learn.chatgpt.com/docs/hooks) can report completed shell calls without an exit code.
A bare Claude command also counts if its foreground result includes an explicit integer zero. Otherwise, use the suggested command.
The helper separates child output from its receipt. The daemon never runs the check. The tracker makes no model calls.

## Lifecycle and limits

Each new native edit renews the reminder. Failed, interrupted, background, unknown or unpaired results leave it pending.
A repeated Stop in the same turn warns instead of blocking again. That warning does not clear the obligation.
SessionEnd removes the session's state. A restart or eviction of a scope loses the reminder; the daemon fails open.
The daemon keeps 256 recent scopes and 512 recent attempts and completions per scope. Evicted tool IDs lose duplicate protection.

Run `uv run pytest -q tests/test_verification_parity.py tests/test_verification_helper.py` for native-shaped hook tests with real check processes.
Run `uv run python scripts/prototype_verification.py` for a synthetic Claude lifecycle trace. Neither command needs credentials.
To check a real installation, opt in inside a disposable home. Make a native edit, run a failing check, and stop.
Expect a reminder. Run a suggested passing check and stop again. Expect no reminder until the next edit.

## Pending-gated Stop rules

A decide rule with `when: verification-pending` runs only on a Stop that has a pending obligation. Use it to ask Jev a semantic question about the final message. The rule never clears an obligation; only a confirmed passing check does.

```yaml
type: decide
name: unverified-claim
event: Stop
when: verification-pending
model: typesafe:jev-1.13
prompt: >-
  Does the assistant's final message claim that tests, builds, or checks
  passed for its latest changes?
outcomes: [claims-verified, no-claim]
reasons:
  unverified: You claim verification, but no configured command passed after the latest edit.
"on":
  claims-verified: block
tier: block
```

With a `warn` gate, this rule blocks only a false verification claim. An honest Stop gets the gate warning. A Stop with no pending obligation skips the rule and makes no model call. `when` requires `event: Stop`. Without `prototype_verification`, nothing is pending, so the rule never runs. An `escalate` action that targets the rule bypasses `when`.