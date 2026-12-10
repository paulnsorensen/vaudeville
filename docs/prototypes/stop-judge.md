# Opt-in Stop judge prototype

The Stop judge is off by default. It runs only when the user's Vaudeville config names the canonical project root. It supports the Claude Code and Codex `UserPromptSubmit`, `PostToolUse`, and `Stop` hooks already supplied by this plugin. It does not activate or install either plugin. Keep the tier at `shadow` while you evaluate it. Set `block` only after you approve enforcement for that project.

## User-only setup

Add one entry to `~/.vaudeville/config` without changing the project's rules. The root must be the canonical absolute project root. Use exactly one credential reference. Never put a literal key in this file. The three route choices are `direct_jev`, `openrouter_jev`, and `openrouter_solar`.

```yaml
stop_judge:
  projects:
    - root: /absolute/path/to/approved/project
      route: openrouter_jev
      tier: shadow
      provider:
        key_file: /absolute/path/to/openrouter-key
      global_instruction_excerpt: >-
        Paste only the pertinent approved global instruction here.
```

`key_file` names the file that contains the key. As an alternative, `key_file_env: VAUDEVILLE_STOP_JUDGE_KEY_FILE` names a variable that holds the file path, not the key. Set that variable in the environment that starts the daemon. Exporting it in a shell after startup does not change the running daemon’s environment. If you change the variable, the daemon must restart with the new environment before it can see the change.

`direct_jev` pins `jev-1.14.0` at `https://api.typesafe.ai`. Use a TypeSafe credential for this route. `openrouter_jev` pins `typesafe/jev-1.14`; `openrouter_solar` pins `upstage/solar-decide-flash`. Both OpenRouter routes pin `https://openrouter.ai/api` and use an OpenRouter credential. A route never falls back to another route, endpoint, or model. The OpenRouter request includes `provider.only` (`typesafe/zdr` or `upstage/zdr`), `allow_fallbacks: false`, `zdr: true`, and `data_collection: deny`. OpenRouter [documents provider preferences for SystemOne](https://openrouter.ai/docs/client-sdks/python/sdks/systemone/README.md). These request fields do not independently prove an account's ZDR setting. Confirm the account or guardrail is set to [ZDR only](https://openrouter.ai/docs/guides/features/zdr) before sending real session context; the request flag alone does not exclude safety retention. For direct TypeSafe, [activate ZDR on the TypeSafe account](https://help.typesafe.ai/articles/9520184411) separately. Do not use this prototype with credentials or sensitive text in prompts.

The operator must paste the global excerpt. The judge does not load global instruction files or build its evidence from transcripts. Claude’s existing background-task check may read its local transcript; that transcript is not sent to the judge. The excerpt is capped at 2,000 characters. On an approved project, Vaudeville keeps at most two prior user prompts, the current prompt, and up to twelve tool category/status labels in daemon memory. After 30 minutes without activity, a session is no longer eligible for judging. Expired entries are removed on subsequent activity, not by a background timer. It sends those fields and at most 2,000 characters of the final reply as JSON data to the selected model. It sends no raw tool input, result body, shell command, path, or credential as tool evidence. A missing session, current prompt, final reply, or fresh context fails open. An over-limit prompt or final reply fails open rather than truncating a critical instruction. Subagent stops, background waits, and repeated stops do not invoke the judge.

Without `batch_rules`, the judge asks a single question. Its answers are `allow`, `continue_deferred`, `continue_instruction`, and `continue_recoverable`. The three continue answers use fixed local messages.

## Batch YAML Stop rules with Jev

To judge several scenarios on the same turn, install the [Stop rules](../../examples/README.md#included-rules) you want in the project's `.vaudeville/rules/` directory. Add their names to the **same project entry** in your user config:

```yaml
      batch_rules:
        - stop-deferred-work
        - stop-missed-instruction
        - stop-recoverable-blocker
```

This replaces the single question for that project; it does not run both. On an eligible Stop, Vaudeville sends the bounded context once to the selected Jev route. Each enabled, matching rule supplies its own question and receives its own verdict. If the user says “Run the check” and the assistant hands the check back, both deferred work and a missed instruction can be recorded. Vaudeville applies the rules' tiers and returns one native Stop response. When the project's judge tier is `shadow`, a batched rule cannot block, even if its own tier is `block`. Unlisted rules keep their existing enforcement.

For a batch warning, block, or feedback message, set the action's `text` in YAML when the correction is the same for every reason. A rule with `reasons` also sends one named reason choice in the same request. Only bucket keys reach Jev; correction text stays local. For `warn` and `block`, a valid bucket supplies the mapped correction when `action.text` is absent. Explicit `action.text` takes precedence. Feedback without `action.text` retains the ordinary reason-key message.

Listing a name does not install a rule. Use an installed, enabled Stop decision rule with an explicit Jev 1.14 model. Batched rules support `allow`, `log`, `warn`, `block`, and `feedback`, including the action for low confidence. A listed rule with another model or an unsupported action is skipped; Vaudeville does not run it separately. Unlisted rules keep their ordinary input: the final reply, not the request history or instruction excerpt.

An empty list disables the context judge for this project. Batching supports the two Jev routes, not Solar. A missing or out-of-vocabulary verdict affects only its rule. If an answer breaks the SDK response schema, the entire reply fails open; Vaudeville does not keep other verdicts from it. A timeout or provider failure does not trigger separate requests. Vaudeville does not log SDK rejection exceptions or raw provider response bodies. These checks do not establish the hosted model's accuracy.

## Safe demonstration of the single-question judge

In an already installed, enabled Claude Code or Codex plugin, start a fresh session at the approved root. Give it `Apply the patch now and run its tests.` and inspect a synthetic Stop with `I have left the patch untouched.` Then give it `Review only. Do not apply the patch.` and inspect the same final reply. The model inputs must differ in `current_user_request`; the first is a candidate for `continue_deferred`, while the second is a candidate for `allow`. Offline test responses demonstrate the wiring, not model accuracy. Do not switch to `block` on the strength of those responses alone. No user profile, guard, or project rule change is part of this prototype.

For a controlled live smoke check, use `uv run python scripts/smoke_stop_judge.py --route openrouter_jev --credential-env YOUR_OPENROUTER_KEY_ENV`. It creates a temporary synthetic project and attempts two decisions; replace the route and credential reference only after checking the selected account. Do not rerun it without an approved live-call budget. In the recorded two-case check, routed Jev classified both cases as expected (2/2). Routed Solar allowed both, so it missed the requested-work case (1/2); keep Solar in `shadow` and do not use it to enforce this rule. These two cases do not establish general model accuracy.

### Distinguish a rejected reply from an allowed Stop

OpenRouter can return a dated build instead of the requested alias. On 2026-12-09, a synthetic request for `typesafe/jev-1.14` returned provider `TypeSafe`, model `typesafe/jev-1.14-20261014`, and choice `continue_deferred`. The old test gateway rejected the hyphenated build before the hook saw that choice. The [trial validator](../../tests/bdd/jev_trial.py) accepts the requested alias and this verified build, not arbitrary suffixes. An unknown identity or malformed choice makes a trial unscoreable; it is not an `allow` judgment.

With the fix, one fresh request through each harness's hook runner blocked Stop when the assistant told the user to run an explicitly requested check. This verifies one case on both hooks, not that either coding agent subsequently ran the check.

## Other zero-data-retention candidates

Neither candidate below is wired into this prototype. Their APIs can return a constrained choice, but that does not establish judgment quality. Both would need a chat adapter and a separate evaluation.

- Groq documents [strict structured output for `openai/gpt-oss-20b`](https://console.groq.com/docs/structured-outputs). Its [data controls](https://console.groq.com/docs/your-data) let customers enable zero data retention.
- OpenAI documents [strict structured output for `gpt-4o-mini`](https://developers.openai.com/api/docs/guides/structured-outputs). Its [data controls](https://developers.openai.com/api/docs/guides/your-data) require approval and configuration for zero data retention. No-training by default is not the same as no retention.
