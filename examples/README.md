# Example Rules

These YAML files are examples, not active rules. Each rule declares its own tier. The three Jev completion rules start in `shadow`: an installed rule can send a request and log a verdict, but it cannot block the agent. Their labeled examples are not measured model accuracy.

## Activating Rules

To try one rule in one project, copy only the file you want and check that Vaudeville lists it:

```bash
mkdir -p .vaudeville/rules/
cp examples/rules/stop-deferred-work.yaml .vaudeville/rules/
vaudeville list
```

For a user-wide rule, the directory is `~/.vaudeville/rules/`. A project cannot override a rule of the same name there. The three Jev rules name `typesafe:jev-1.14.0`; use them only with a provider and retention policy you have approved.

## Why so few?

Vaudeville started with a larger example set, most of which we removed because they didn't survive a design audit. The principle: **a rule must change behavior at some reachable tier, or it's performance theater.** Past-tense violations the SLM sees only after the damage is done (turn already wasted, summary already written, sycophantic opener already said) cannot be fixed by a `Stop` hook — block tier just makes the next turn worse, and warn tier is a memo into the void.

The shipped set is what survived. See `skills/rule-audit/SKILL.md` for the framework, or run `/rule-audit` against your own rule directory.

## Included Rules

| Rule | Event | Tier | What it catches | Recoverable in next turn? |
|------|-------|------|-----------------|---------------------------|
| `deferral-detector` | PreToolUse | warn | PR review replies that defer to follow-up PRs / future tickets | Tool runs at warn; block tier prevents the comment posting |
| `git-gate` | Stop | shadow | Asking permission to commit/push when work is clearly done | Yes — the agent can complete the authorized operation |
| [stop-deferred-work](rules/stop-deferred-work.yaml) | Stop | shadow | Handing back work the user asked the agent to do | Yes — do the requested work |
| [stop-missed-instruction](rules/stop-missed-instruction.yaml) | Stop | shadow | Ignoring an applicable instruction that the user has not superseded | Yes — follow the instruction |
| [stop-recoverable-blocker](rules/stop-recoverable-blocker.yaml) | Stop | shadow | Stopping despite a specific, permitted alternative | Yes — try that alternative without exceeding permission |

**What the rules can see:** An ordinary Stop rule sees only the final assistant reply. The paired examples in these files also show which request or instruction would change a verdict. Installing a rule does **not** give it that extra evidence or select a zero-data-retention route. The [opt-in prototype](../docs/prototypes/stop-judge.md) gets that evidence but currently asks for a single verdict. It does not automatically run the YAML files.

## Tier model

The `tier` field is the single switch — one value, one behavior.

| Tier | What happens on a violation |
|------|-----------------------------|
| `disabled` | Rule is loaded but never evaluated |
| `shadow` | Verdict logged to stderr/telemetry only; invisible to Claude and you. Used for tuning. Continues evaluating subsequent rules. |
| `log` | Records the decision without blocking. Other matching rules still run. |
| `warn` | 🪫 systemMessage shown to you and injected into next-turn context. Used by the deferral-detector example. |
| `block` | Action is rejected: PreToolUse blocks the tool call; Stop forces Claude to keep working. Loop guard: when a Stop or SubagentStop event carries `stop_hook_active: true`, a block becomes a warn, so a misfiring rule cannot loop forever. The event log records the downgrade `stop-hook-active`. |

## Promoting to block

A labeled example is not evidence of runtime precision. Observe the rule first. Promote it only after checking which real stops it would have blocked, including legitimate stops.

The promotion ladder (enforced by `/tier-advisor`):

| Promotion | Min samples | Min precision | Violation rate |
|-----------|-------------|---------------|----------------|
| shadow → warn | ≥50 | ≥70% | 2%–40% |
| warn → block | ≥200 | ≥85% | 5%–30% |

Workflow:

```bash
# After you've used the rules for a while…
/tier-advisor                  # see which rules have data supporting promotion
/rule-admin promote <name>     # apply the recommendation
```

If the data doesn't support promotion, leave the rule at warn — that's working as designed, not a failure.

## Rule Format

```yaml
type: decide                # decide | rewrite
name: my-rule                # unique identifier, matches the filename
event: Stop                  # Claude Code hook event to trigger on
matcher: "*"                 # optional tool-name matcher (PreToolUse/PostToolUse)
model: anthropic:claude-haiku-4-5   # optional; defaults to config default_model
prompt: |                    # few-shot classification prompt
  Classify as "violation" or "clean".
  ...
outcomes: [violation, clean] # labels the model may return
reasons:                     # optional map of outcome -> canned reason text
  violation: "explain why"
"on":                         # outcome -> action
  violation: block
tier: warn                   # disabled | shadow | log | warn | block
draft: false                 # true skips loading while iterating
test_cases:                  # eval fixtures for `uv run python -m vaudeville.eval`
  - text: "example violation text"
    outcome: violation
  - text: "example clean text"
    outcome: clean
unsure:                      # optional low-confidence gate; requires model: typesafe:*
  below: 0.7                 # substitute action fires when confidence < below, in (0, 1]
  action: warn                # action to substitute for the on: action
  outcomes: [violation]       # optional non-empty subset of outcomes to gate; omit to gate all
```

A null confidence (the model reports none) never triggers `unsure:`; the
rule keeps its `on:` action.

A `type: rewrite` rule replaces `outcomes`/`on`/`reasons` with `target` (a
list of `tool_input.*` field paths to rewrite) and has no `test_cases`.

## Designing new rules

Before writing a YAML, run the impact filter:

1. **Which event will catch this?** (PreToolUse / PostToolUse / Stop / UserPromptSubmit)
2. **Has the damage already happened by then?** If yes, the rule must either `tier: block` (force a corrective continuation) or move earlier in the lifecycle.
3. **What's the highest reachable tier where this changes behavior?** If even `tier: block` can't fix the violation usefully (e.g., "you said 'Great question!'" — can't unsay it), don't write the rule.
4. **Is the pattern structural?** Terminal regex like "Shall I…?" should be a hard hook (≤100ms) instead of an SLM rule (1-5s).

Use `vaudeville:add-hook` to write a semantic rule or route a structural hook. Apply this filter before writing either one.

## Tooling

| When you want to… | Use |
|-------------------|-----|
| Add a new rule | `vaudeville:add-hook` |
| Tune an existing rule against test cases | Edit the rule, then run `uv run python -m vaudeville.eval --rule <name>` |
| Check eval accuracy | `uv run python -m vaudeville.eval --rule <name>` |
| Promote/demote based on runtime data | `/tier-advisor` then `/rule-admin` |
| Audit rule design (find useless rules) | `/rule-audit` |
| Suggest hooks from your session history | `/hook-suggester` |
