# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Add an opt-in verification reminder for Claude Code and Codex CLI. It stays pending after a native edit until a configured check passes.
- Add an opt-in Stop judge for Codex and Claude Code. It compares the final reply with the request and an approved instruction excerpt using Jev or Solar Decide Flash.
- Let an approved project batch named YAML Stop rules in one Jev request. Each rule keeps its own verdict and tier. This is off by default for both harnesses.
- Add five CLI and live-hook behavior scenarios with real rule persistence, daemon enforcement, and an installed-wheel smoke check.
- Decide rules can declare an optional `unsure:` gate (`below`, `action`, `outcomes?`) that substitutes an action when a `typesafe:*` model's confidence falls below a threshold
- `/hook-suggester` mines final assistant messages for semantic `Stop` rule candidates and gives real examples as candidate `test_cases`; session analytics gains a `final_messages` table

### Changed
- Command hooks use a ready plugin environment directly and fall back to uv only before reading an event.
- The lockfile updates AnyIO from 4.13.0 to 4.14.2 and Pygments from 2.19.2 to 2.20.0.
- Claude Code `Stop` rules skip a stop while the transcript shows a background subagent that has not reported back; a stopped or crashed subagent, or a launch older than two hours, no longer suppresses them
- `events.jsonl` `confidence` is now nullable (null when the model reports none), and gains `unsure`, `unsure_below`, and `confidence_missing` fields
- Dataset-based rule evaluation now builds and scores inline test cases through pydantic-evals
- Rules are now typed `decide`/`rewrite` YAML (`type`, `outcomes`, `on`, `reasons`, `target`) validated by pydantic, replacing the untyped `labels`/`message`/`threshold` format
- Classification runs through pydantic-ai against a configurable hosted model provider (set in `~/.vaudeville/config`), replacing local Phi-4-mini inference
- `/vaudeville:setup` now runs a single `uv sync` and writes `~/.vaudeville/config` instead of selecting an MLX/GGUF backend
- `--json` emits rule summaries, and `--calibrate --rule` emits confidence reports.

### Removed
- MLX backend, GGUF backend, and the `vaudeville setup` model-download step
- The old `labels`/`message`/`threshold` rule fields
- `--cross-validate` and `just eval-cv` are no longer available.

### Fixed
- `vaudeville path` prints the full rule file path without wrapping it to the terminal width.
- A `Stop` or `SubagentStop` event with `stop_hook_active: true` no longer blocks again; the block is capped to `warn` and logged with `downgrade: stop-hook-active`, so a misfiring `Stop` rule cannot loop

### Upgrade Note
Old-format rules (`labels`/`message`/`threshold`, no `type:`) fail the typed
schema and are skipped silently at load, with only a daemon-log warning. Run
`vaudeville validate` to find rules skipped this way, then rewrite them as
`type: decide` (or `type: rewrite`) per the README "Authoring Rules" section.

## [0.1.0] - 2026-04-11

### Added
- SLM-powered semantic hook enforcement for Claude Code
- MLX backend (Apple Silicon) and GGUF backend (x86_64/Linux)
- YAML rule format with few-shot prompt templates
- Fail-open design — daemon down or inference error never blocks sessions
- Eval harness with leave-one-out cross-validation
- 25 Claude Code hook events supported
- Back-truncation and prompt injection defenses
- Draft sycophancy-detector rule with 72 eval cases from session JSONL
- Draft fake-green-detector rule with 47 eval cases from session JSONL
- Draft-skip support in `load_rules` so draft rules are excluded from loading/eval
- `--eval-log` flag for JSONL regression tracking in eval harness
- `repeat_penalty=1.1` to GGUF backend for reduced repetition
- Event timing guidance (PreToolUse vs PostToolUse vs Stop) in README
- Quick start guide, bundled rules table, and troubleshooting section in README

### Fixed
- Negation-aware verdict parsing — "not a violation" no longer matches as violation
- SentencePiece `▁` prefix normalization in `compute_confidence`

### Changed
- Split `eval.py` into `eval.py` + `eval_report.py` to stay within complexity budget
