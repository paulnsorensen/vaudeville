---
owner: paulnsorensen
last_verified: 2026-12-09
confidence: high
---
# Jev decision capabilities

Jev answers typed semantic questions rather than generating free text.
Its upstream and installed adapter capabilities are broader than Vaudeville's current string-outcome rule schema.
This page separates model capability from supported application configuration.

## Typed question forms

Jev decision capabilities include the following forms in inspected TypeSafeModel 2.47.0.

| Primitive | Semantic question | Application exposure today |
| --- | --- | --- |
| Boolean | Does this predicate apply? | Encode yes/no as string outcome labels. |
| Pick-one choice | Which declared category applies? | Supported string outcomes. |
| Optional pick-one | Does none of the offered categories apply? | Use an explicit string label; nullable outcomes are not exposed. |
| Multi-label | Which options independently apply? | Not exposed by the current YAML output schema. |
| Bounded yes-probability | How strongly does the predicate apply? | Not an output field; current confidence comes from metadata. |
| Ordered rubric | Which described severity level applies? | Current string labels have no ordinal behavior. |
| Nested questions | Which separate properties apply? | Not exposed beyond outcome and optional reason. |

Pydantic's [Decision models](../sources/decision-models.md) documents these bounded question mappings.
A probability field is not arbitrary number generation.
An ordered rubric requires described levels.
[TypeSafe (Jev)](../sources/typesafe-jev.md) explains the model's typed decision role.

## Installed version and current application

Jev decision capabilities are version-sensitive.
The inspected environment has pydantic-ai-slim and pydantic-evals 2.47.0.
Its TypeSafeModel source confirms the listed primitive forms.
It has no separate models/decision.py module.
Current upstream documentation includes newer names and API forms.
This page does not claim those forms work in the installed version.
Vaudeville builds a string-Literal outcome and optional reason field.[^1]
Jev rules cannot declare reason: text.
Use an LLM for corrective rewrite text.[^2]
See [supported rules](./supported-rules.md).

## Independent judgements

Jev decision capabilities do not make simultaneous field answers depend on each other.
The Decision models source states that fields in one request are independent.
A separate reason question is not guaranteed to be conditioned on another answer.
Dependent judgements need separate steps.
A model answer is not proof that an observed test succeeds.

## Computation and generation limits

Jev decision capabilities differ from exact computation.
TypeSafe AI's [Jev 1.13 jaggedness](../sources/jev-1-13-jaggedness.md) warns about counting, date comparisons, and generation.
Counts, elapsed time, and verification exit codes should not become guesses about prose.
The source also warns about literal instructions, conflicting criteria, and option-order effects.
These are source constraints, not measured runtime accuracy in this research.

## Context available at Stop

An ordinary Stop rule sees the final assistant message. “I have left the patch untouched” can mean that the agent ignored an edit request or that it followed a review-only request. Changing the model cannot recover that distinction. The opt-in Stop judge supplies the current request, limited prior requests, an operator-approved instruction excerpt and recent tool categories from the same session.[^3] The excerpt is not an automatic or complete reading of global AGENTS.md. A shell tool event does not prove that tests passed.

By default, the context judge asks for one typed choice covering all three scenarios. To record overlapping violations, an operator can list installed Stop rules in the project's `batch_rules`. Vaudeville sends the bounded context once to Jev and applies each rule's verdict and tier separately. The project shadow tier prevents blocking but still sends evidence to Jev. A missing verdict cannot block. Neither mode adds persistent obligations to ordinary rules; see [stateful rule patterns](../ideas/stateful-rule-patterns.md).[^3]

A routed Jev reply can name the dated build rather than the requested alias. The Stop trial requested `typesafe/jev-1.14` and received `typesafe/jev-1.14-20261014`. Check the provider, build and typed choice separately. If a check fails, record a missing verdict, not a model decision to allow Stop.[^4]

[^4]: docs/prototypes/stop-judge.md:35-39; tests/bdd/jev_trial.py:5-6,15-36; tests/bdd/test_stop_judge_wire.py:88-124; scripts/smoke_stop_judge.py:89-94,103-120.
[^3]: vaudeville/server/harness/claude_code.py:66-72; vaudeville/server/hook/stop_judge.py:67-74; tests/test_stop_judge_isolation.py:93-112; docs/prototypes/stop-judge.md:25-27.

[^1]: vaudeville/server/agents/output_types.py:20-43; pyproject.toml:27-35; TypeSafeModel 2.47.0 class documentation and question mapping inspected on 2026-10-12.
[^2]: vaudeville/rules/models.py:92-99; vaudeville/server/agents/rewrite.py:21-23,39-54.

_Source: Repository revision 127ee2f, installed TypeSafeModel 2.47.0, and linked primary sources · Updated: 2026-10-12 · Supersedes: none_
