# Verification for Markdown-only pull requests

On 15 December 2026 the owner approved lighter CI for Markdown-only pull requests. The MVP coordinator approved the [specific eligibility boundary](https://github.com/realkarych/kora/issues/2404#issuecomment-7718771651) under the owner's delegation of technical decisions. This amends only the [editorial scope of CI admission](approved-verification-audit-2026-10-29.md#ci-admission). The [verification policy](../../AGENTS.md#development-verification), independent reviews, plan approvals and stricter requirements of individual changes still apply.

## What qualifies

The [workflow](../../.github/workflows/ci.yml) takes the [classifier](../../scripts/ci/editorial_scope.py) from the approved PR base. Every changed path must be a qualifying edit. The base must be the merge base in a complete local repository. The classifier reads both committed blobs for each candidate, using full object IDs, [raw Git modes and NUL-separated paths](https://git-scm.com/docs/diff-format#_raw_output_format). Each side must be an ordinary non-executable file with at most 1 MiB of UTF-8 text and no NUL bytes.

- Existing Markdown under `docs/` and `knowledge/` can change substantively, subject to the exclusions below. Only simple ASCII path components and the exact lowercase `.md` suffix qualify.
- The two named instruction files `AGENTS.md` and `.claude/skills/kora-verify/SKILL.md` qualify as data. The proposed instructions cannot approve their own change. Apply the trusted [base review rules](../../AGENTS.md#code-review-rules) and [TM-12](../../docs/threat-model.md#threat-scenarios-and-controls).
- The root `README.md` supplies [package metadata](../../pyproject.toml). Its existing conservative plain-prose wrapping and trailing-newline rule remains.

Use full CI on any other path, mixed code change, addition, deletion, rename, symlink, mode or submodule change, unknown path, ambiguous input or unavailable history. An empty change cannot qualify. Missing classification or proof cannot authorize reduced coverage. Every push to master, schedule and manual dispatch keeps full CI.

## Inputs that need runtime checks

| Changed document | Reason for full CI |
| --- | --- |
| `knowledge/architecture/current.md` | [Architecture map size](../../tests/architecture/test_documentation_budget.py) |
| `knowledge/architecture/detailed.md` or `docs/decisions/0026-package-layers.md` | [Permitted imports and their layer table](../../tests/architecture/test_import_layers.py) |
| `knowledge/specs/ir.md` | [CEL cost regression](../../tests/cel/test_cel_cost_regression.py) |
| `knowledge/specs/protocols.md` | [Tool policy](../../tests/plugins/policy/test_tool_policy_layers.py) |
| Markdown in `knowledge/specs/examples/` or `knowledge/specs/artifacts/` | Inputs adjacent to [executable schema examples](../../tests/ir/support.py) |
| A newly eligible document containing the literal `ir.schema.json` immediately followed by `#/$defs/` in either revision | [Repository schema fragment resolution](../../tests/ir/test_ir_schema_generation.py) checks both the targets and the minimum number of references. Removing one can matter. |

When a check, build, generator or fixture starts consuming Markdown, inspect its inputs and both sides of the change. In the same PR either keep that check on the document path or exclude its inputs from reduced coverage and add a regression. A new reader can change this decision even when the document itself is unchanged.

## Evidence and limits

The existing document, link, diagram, example, template, security and changed-test repetition jobs remain. The [Markdown lint exclusions](../../.markdownlintignore) still cover `knowledge/research/`. The lighter path omits the scaffold matrix including static and runtime lanes, optional runtime probes, the CEL producer, browser installation and execution, and mutation tooling. The [protected joins](../../scripts/ci/require_outcomes.sh) still verify the classification and their expected outcomes. A positive admission result does not claim that skipped tests executed.

For the 100 parent/commit pairs ending at `b41551d9`, 27 changed Markdown alone. The previous classifier selected none. The candidate selected 16 with complete history, including changes to agent instructions. The separate [#2402](https://github.com/realkarych/kora/pull/2402) pair also qualifies in local replay. Its earlier CI failures stand. These are classification results, not measured time savings. Use full CI for the classifier change itself. If eligibility is too broad, restore full coverage for the affected path through the normal approval process.
