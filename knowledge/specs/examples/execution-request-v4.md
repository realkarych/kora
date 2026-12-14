# Version-four SQL command request examples

These fixtures exercise the [December command data contract](../execution-request.md#8-version-four-canonical-sql-commands). All IDs, measurements and pinned content digests are synthetic. A complete byte vector establishes encoding and equality for its synthetic case. Runtime qualification requires the original accepted owners and the separate [Seal proof](https://github.com/realkarych/kora/issues/2221).

## Canonical identities

Hash the UTF-8 JSON inside the code blocks, with no BOM or final LF. The snapshot block is the inner string in the saved JSON column. The Claim digest uses the logical map, independently of that string. The full request uses the common Unicode member order. Its arrays preserve declaration and operand order.

| Value | Bytes | SHA-256 |
| --- | ---: | --- |
| Baseline input file | 58 | `d90a7f2ef657a5cfc58c8c4d3dba0a1888de6f360959fbb2d7e532a027b0eaed` |
| Version-3 saved snapshot | 156 | `04f016f0a6f2086570eaac35aa4eb9ec90c31d3b67f596194504cfc654a99b28` |
| Ordered Claim map | 126 | `8ab34e42ab3997a2e06af8b16ab869f8338597284bf531b50e911f0b489ffd3e` |
| Baseline request | 2792 | `c9a4b866cd0748b48ca6e56ae3f60cf4d31e05ec005d2edddbf818cd802cc1c6` |
| Baseline resolved config | 211 | `3968337195100f8b005f1114c1b9d9a759dff9105b04eed1afeb258da382deb4` |
| Baseline request with a different accepted target version | 2792 | `731aabcc0083d3e9794694f5a1360c69cd406849f37013ab10e5cbeeeca7a95b` |
| Literal checkout | 67 | `d8364877fbc79bb5b235b886ce55cba5b960166216c9d301a03c0a23543772df` |
| Direct VcsRef checkout | 129 | `74b1fe9962a03271872b51b1de19b11a8340b89c994942d64984e43f070f27b3` |
| Confirmation checkout | 344 | `851de9d98bf51613d6e81c928f990de2a868d343594a5a31c8a6ed77bee98721` |

### Baseline input file

```json
{"query_path":"sql/hub_minute.sql","task_id":"hub-minute"}
```

### Saved snapshot and Claim map

```json
{"version":3,"inputs":[{"name":"target","source":{"kind":"artifact","artifact_version_id":"01ARZ3NDEKTSV4RRFFQ69G5FB3"},"path":null,"relation":"consumed"}]}
```

```json
{"target":{"source":{"kind":"artifact","artifact_version_id":"01ARZ3NDEKTSV4RRFFQ69G5FB3"},"path":null,"relation":"consumed"}}
```

### Full request

```json
{"attempt_id":"01ARZ3NDEKTSV4RRFFQ69G5FB2","config":{"cmd":["etl","dev-run","--task","{{ inputs.target.task_id }}","--json=out.json"],"env":{"ETL_ENV":"dev"},"output_file":"out.json","workspace":{"repo":"dwh/etl","rev":"abcdef1234567890abcdef1234567890abcdef12"}},"deadline":{"value":{"at":"2026-01-01T01:00:00.000000Z","clock_uncertainty_us":"250001","grace_seconds":30,"scope_id":"01ARZ3NDEKTSV4RRFFQ69G5FB2","scope_kind":"attempt"},"version":1},"execution_policy":{"namespace_revision":7,"semantics":"kora.execution.v1","values":{"namespace":{"require_protected_execution":false},"node":{"tool_policy":{}}}},"feedback":null,"graph":{"contract_digest":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","semantics":"kora.execution.v1","version_id":"01ARZ3NDEKTSV4RRFFQ69G5FAX"},"input_bindings":[{"name":"target","path":null,"relation":"consumed","source":{"artifact_version_id":"01ARZ3NDEKTSV4RRFFQ69G5FB3","kind":"artifact"}}],"kind":"command","limits":{"stall_after_us":"900000000","timeout":"1h"},"materialized_inputs":[{"sha256":"sha256:d90a7f2ef657a5cfc58c8c4d3dba0a1888de6f360959fbb2d7e532a027b0eaed","size":58}],"node_path":"baseline","price_table":{"effective_from":"2026-01-01T00:00:00Z","id":"01ARZ3NDEKTSV4RRFFQ69G5FB1","namespace_id":null,"normalization_version":1,"prices":{"synthetic-model":{"cache_creation_1h":null,"cache_creation_5m":null,"cached_input":null,"input":"1.25","output":"0","reasoning":null}},"version":1},"protected_paths":["Makefile","tests/**"],"providers":{"harness":null,"runtime":{"implementation_version":"1.0","name":"local","selection_id":"01ARZ3NDEKTSV4RRFFQ69G5FAZ","selection_revision":1},"vcs":{"implementation_version":"1.0","name":"git","selection_id":"01ARZ3NDEKTSV4RRFFQ69G5FB0","selection_revision":1}},"publication":null,"render_profile":"kora.jinja2.v1","rendered":{"cmd":["etl","dev-run","--task","hub-minute","--json=out.json"],"workspace_revision":{"source":"rev","value":"abcdef1234567890abcdef1234567890abcdef12"}},"resources":[],"retry_policy":{"interpretation":"kora.sql-codex-fresh-retry.v1","max_attempts":1},"retry_source":null,"run_id":"01ARZ3NDEKTSV4RRFFQ69G5FAW","secret_aliases":{},"sql_measurement":{"comparator_sha256":"sha256:4444444444444444444444444444444444444444444444444444444444444444","engine_archive_sha256":"sha256:2222222222222222222222222222222222222222222222222222222222222222","expected_rows_sha256":"sha256:5555555555555555555555555555555555555555555555555555555555555555","operands":[],"query_sha256":"sha256:6666666666666666666666666666666666666666666666666666666666666666","runner_sha256":"sha256:3333333333333333333333333333333333333333333333333333333333333333","snapshot_sha256":"sha256:1111111111111111111111111111111111111111111111111111111111111111","snapshot_size":1024},"version":4}
```

The resolved config identity hashes the complete canonical `config` subobject. For the alternate vector, change only the original target version from `01ARZ3NDEKTSV4RRFFQ69G5FB3` to `01ARZ3NDEKTSV4RRFFQ69G5FB4`. That hypothetical source has the same input-file bytes. Replaying the alternate for the original attempt conflicts.

## Ordered sources for the six declarations

Each suffix below is appended to `01ARZ3NDEKTSV4RRFFQ69G5` to give a distinct canonical artifact version ID in this synthetic history. Direct input entries use source kind `artifact` and path null. `L2/2` denotes source kind `subgraph_input`, with list version `L2`, index 2 and path `hypothesis`. `B8/forwarded` denotes source kind `forwarded_artifact` with path `baseline`. Every relation is `consumed`.

| Alias | Suffix | Original value |
| --- | --- | --- |
| `B3` | `FB3` | Whole Target. |
| `C4` | `FB4` | Same-iteration accepted change. |
| `L2` | `FC2` | Original Hypothesis list. |
| `M7` | `FM7` | Same-iteration accepted candidate MetricsReport. |
| `B8` | `FB8` | Original baseline MetricsReport. |
| `E9` | `FE9` | Accepted ordered Candidate export. |
| `S1` | `FS1` | Accepted selected Candidate. |
| `R3` | `FR3` | Original baseline CommandResult. |
| `R4` | `FR4` | Same-iteration candidate CommandResult. |

| Declaration | Ordered name and source pairs | Ordered SQL operands as metric and result pairs |
| --- | --- | --- |
| `baseline` | `target=B3` | Empty. |
| `attempt.dev_run` | `change=C4`, `hypothesis=L2/2` | Empty. |
| `attempt.equivalence` | `run=M7`, `baseline=B8/forwarded`, `change=C4` | `(B8,R3)`, `(M7,R4)`. |
| `attempt.accept` | `change=C4`, `metrics=M7`, `hypothesis=L2/2` | Empty. |
| `select_best` | `candidates=E9`, `baseline=B8` | `(B8,R3)`, `(M7,R4)` for this one-member export. |
| `confirm_gain` | `best=S1`, `baseline=B8` | `(B8,R3)`. |

The two resource-bearing commands use their graph-pinned `pack_candidate.py` and `select_best.py` manifests. The admitted `sql_measurement.query_sha256` is present as a digest on the three measuring commands and null on the others.

## Checkout representations

Use the literal for baseline and both utility commands.

```json
{"source":"rev","value":"abcdef1234567890abcdef1234567890abcdef12"}
```

Use the exact change's recorded Git pair for `dev_run` and `equivalence`.

```json
{"base_commit":"abcdef1234567890abcdef1234567890abcdef12","source":"from_ref","value":"1111111111111111111111111111111111111111"}
```

Use the distinct closed confirmation projection. In this synthetic history its original approved VcsRef is C4, and its exact approval, rollout output and soak wait have the recorded IDs below.

```json
{"approval_id":"01ARZ3NDEKTSV4RRFFQ69G5FB5","base_commit":"abcdef1234567890abcdef1234567890abcdef12","change_artifact_version_id":"01ARZ3NDEKTSV4RRFFQ69G5FB4","rollout_artifact_version_id":"01ARZ3NDEKTSV4RRFFQ69G5FB6","soak_wait_id":"01ARZ3NDEKTSV4RRFFQ69G5FB7","source":"approved_deployment","value":"1111111111111111111111111111111111111111"}
```

## Binding and selection cases

| Changed observation | Required result |
| --- | --- |
| Same input bytes at another version, a different Hypothesis index or a sibling forwarding source | Refuse the source substitution even when the ordered file descriptors match. |
| Same metrics bytes with a different successful measurement attempt, or the right Candidate value at another collection position | Refuse the original operand or occurrence mismatch. |
| Same commit and base under another repository anchor or publication binding revision | Refuse the VcsRef-backed checkout in either variant. |
| Same deployed SHA from another rollout or an uncompleted or different soak wait | Refuse the confirmation checkout basis. |
| Comparator output is exit 0, but the operator supplied another valid same-run result file in place of the original operand | Refuse the comparator evidence even when both saved result pairs are independently valid. |
| Candidate's accepted comparator has exit 3 or belongs to another original pair | Refuse the candidate evidence for selection. |
| Baseline median 50,000,000 and candidate median 42,500,000 | The representable `cpu_seconds` values `0.01` and `0.0085` recover the exact integers. The candidate meets the exact 15 percent threshold. |
| Candidate median 42,500,001 for the same baseline | The exact integer comparison is below the threshold. |
| A delivered number `1801439.8509481987` admits both original integer candidates 9,007,199,254,740,993 and 9,007,199,254,740,994 under the runner projection | The representation has no unique inverse. Refuse the handoff even with an otherwise eligible original pair. |
| A required SQL result expires while the original request body remains available | Exact authorized metadata replay preserves the saved identity and reports the request body’s actual availability. A separate retained-byte use of the expired result refuses. |

These are encoding and synthetic arithmetic cases. The controlled baseline, candidate and post-rollout SQL measurements establish the live result under their own qualification.
