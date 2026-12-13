# December SQL list examples

These are static vectors for the [two saved roles](../sql-aggregate-limits.md). The Git publications and measurements below are synthetic. They supply no accepted owners or authority to run the graph.

## Authored inputs

The [illustrative IR](sql-optimization.ir.yaml) at `e83bd8bc` has no `maxItems` on the Hypothesis response. The [December authoring draft](https://github.com/realkarych/kora/issues/2085#issuecomment-7619034117) sets it to five. Both specify `over: hypothesis`, three active bodies, skipped failures and exactly two complete Candidate readers, `select_best.candidates` and `bundle.all`. Neither the prompt nor the schema alone enforces byte limits.

| Input | SHA-256 | Bytes for command resources |
|---|---|---:|
| Illustrative IR | `7655f31ba556480c32913a3f32c2790580ad3804d198414039a890c6a33b9cc4` | — |
| December draft | `8620964149ba3b627f17535de1c6bb9c2b2a77a29f20d6994455a60bd126921c` | — |
| Draft `pack_candidate.py` | `1b2067870df27b8b59a4a518f8ce7aa369884957c39e5909a53e0b198c17162e` | 3,955 |
| Draft `select_best.py` | `eac8564ac49a9101faa0eaf664160773276ead8599f9e799912c6579754b143d` | 6,446 |

The four CEL expressions cover review and comparator success, rejection feedback, approval and rollout. None reads a Candidate. The Bundle prompt counts `all` and reads the winning commit, branch, CPU seconds and gain, and baseline CPU seconds. Its workspace selects `best.change`. Confirmation uses the winner and baseline with `best.hypothesis.task_id` and `baseline.output_path`. These template and typed path reads must not force a whole Candidate CEL projection. Verify every [saved path set](../ir.md#75-projections-and-typed-conversion) through the actual producers, exports, retry and collection before activation. In isolation an empty path set cuts the array to `[]`, whereas a whole read of 7,236 bytes refuses.

## Reconstruct the five inputs

Use compact canonical UTF-8 without a trailing newline. For each zero-based index `i`, substitute its decimal digit for `I` below. Replace `S` with the corresponding character of `9b62f` repeated 40 times. Append lowercase ASCII `x` characters to the end of `rationale`, `branch` and `output_path` inside the strings until the respective complete objects occupy 818, 512 and 64 bytes.

```json
{"rationale":"I é \"UTF-8\" \\ ","task_id":"fixture/throughput","title":"Range variant I"}
```

```json
{"base_commit":"028ded151977c5c2e6c6dfc5e502098fccebf07a","branch":"kora/sql_optimization/local-handoff/occurrence-I-","changed_paths":["sql/query.sql"],"commit":"S","diff_stat":"1 file changed","pushed_by":{"display_name":"Local handoff fixture","kind":"local_service","provider_instance":"sql-reference-git","stable_id":"sql-reference-publisher"},"repo":"dwh/etl"}
```

Use `{"cpu_seconds":0.0078,"output_path":"/fixture/0/"}` before padding for index 0. For the other records replace the index and compute `cpu_seconds` as the integer batch median divided by 5,000,000,000. Use index `-1` for the baseline. Pack each Candidate with the three complete objects and explicit null gain.

| Input | Baseline | 0 | 1 | 2 | 3 | 4 |
|---|---:|---:|---:|---:|---:|---:|
| Median in ns | 50,000,000 | 39,000,000 | 36,000,000 | 41,000,000 | 36,000,000 | 49,000,000 |

| Canonical value | Bytes | SHA-256 |
|---|---:|---|
| Five Hypotheses, 21 CEL values | 4,096 | `aafade980e7d6e003ec5acf22d2d185b97f9004cb4c5b3f3e5f1e7065d69b910` |
| Five Candidates, including index 4 below the floor | 7,236 | `640b47b8643154ec32b030deed5787bcbe75f2d3aa7866cb4337d63519492226` |
| Winner at index 3, gain `28.0` | 1,446 | `f80b6c6a31036fbc3af842d61ead8592456102067f5f1e37c52e6bffa75a485e` |

Index 3 beats index 1 on commit. Omit failed index 2 and the same winner moves to position 2. With only index 3 successful its position is 0. For `[A,B,C]` finishing C, A, B with B exhausted, the collection is `[A,C]` with source indices 0 and 2. Refuse a foreign export with identical bytes, a shifted source index, swapped measurements with equal medians or two occurrences sharing the winning key. Empty input and a sole index 4 give no winner.

## Size checks by owner

| Boundary | Calculation for admitted complete values |
|---|---|
| Producer and collector | Prefix arrays of length 0 through 5 occupy 2, 820, 1,639, 2,458, 3,277, 4,096 bytes and 2, 1,448, 2,895, 4,342, 5,789, 7,236 bytes respectively. Five packed sources total 7,230 bytes before the six array delimiters. |
| Framing and storage | The canonical Hypothesis text as one compact JSON string occupies 4,188 bytes here, before RPC metadata and delimiter. For raw UTF-8 length R up to 1,048,576, outer JSON string encoding can require up to 6R + 2 bytes as a conservative bound with ASCII escapes. Check actual frame length plus the remaining stream charges against the selected launch limits. Even valid raw text can fail there. With canonical stages and prepared caps equal to each array maximum, the private payload peaks are 8,192 and 14,472 bytes respectively, before overhead and other live stages. |
| Body commands | One pack pass reads up to 512 + 64 + 4,096 = 4,672 bytes of original file sources to emit up to 1,394 bytes. Three simultaneous such passes account for 14,016 source bytes and 4,182 output bytes. Each distinct pass pays for the source list again. |
| Selection and confirmation | Selection files total at most 7,236 + 64 = 7,300 bytes. Add every original evidence read separately. For example, six synthetic stdout captures of 5,265 and five times 5,267 bytes add 31,600 bytes for one read each. Confirmation files total at most 1,460 + 64 = 1,524 bytes. |
| Bundle | The canonical object with keys `all`, `baseline` and `best` adds 28 bytes. The example uses 8,774 bytes. The upper bound is 7,236 + 64 + 1,460 + 28 = 8,788 bytes, or 8,799 with the single enclosing `inputs` field. The latter fragment can reach depth 19. |

To reach the widest display, change the baseline and index 3 medians to 50,000,001 and 35,000,000 ns. Rebuild both 64-byte metrics, using `/fixture/` before padding their paths. The selected display is `30.000001399999974`, giving the full 1,460-byte winner.

These figures count logical bytes. For example, five [stored child projections](../ir.md#producer-and-storage-rules) can cost up to 5 × 8,515 = 42,575 encoded bytes to read, with only one child held alongside the destination. The [v2 evaluator](../schema-validation.md#2-exact-capacities) separately admits each actual call against its certificate, including 268,435,456 variable bytes and 1,048,576 auxiliary entries. Charge all simultaneous calls and prepared holders. For [command preparation](../data-model.md#command-input-preparation-issue-106) budget all concurrent slots, 64 KiB pulls and the 16 MiB member buffer per pass. Check 1,024 reads and 512 MiB per pass, four passes and 1 GiB read per attempt, 64 files and 256 MiB output, 512 MiB staged across generations and 1 GiB outstanding per Worker. Keep the 16 MiB upload part and 256 MiB cumulative caps. Include each owner’s actual live copies and held reservations. The [v4 request](../execution-request.md#selection-and-canonical-body) has its own 1 MiB and depth-16 limits and carries ordered descriptors for the files. The [renderer proposal](https://github.com/realkarych/kora/issues/1640#issuecomment-7083447929) budgets 256 KiB for the complete typed context at depth 32. The fragment above excludes parameters, remaining context, template, working state and transport. Installed frame, renderer and concurrency qualification are still required.

## First excess

Add one ASCII byte to the padded Hypothesis, VcsRef or MetricsReport to reach 819, 513 or 65 bytes. Reject each even in a short list. In the full arrays one enlarged Hypothesis also yields 4,097 bytes and a corresponding packed size of 1,447 and collection size of 7,237. The aggregate excess necessarily coincides with a member or count violation. Check independent admission before allocating the complete array. Reject a sixth member even with small values.

For a separate depth check, add a permitted property containing 14 nested arrays around integer zero to a minimal Hypothesis. Its list depth is 16. The packed Candidate reaches 16 and its collection 17. One more array exceeds all three limits. The existing whole-root depth-16 decoder refuses even the first collection. This is a reason to require separate support for the collector and every full reader.
