# First CommandResult observation wire evidence

The first input-free LocalRuntime command uses the [accepted Worker envelope](../specs/api-and-agent-surface.md#first-localruntime-command-result-upload) and [original-source acceptance rule](../specs/execution-content.md#first-localruntime-command-result-acceptance). The [owner decision](https://github.com/realkarych/kora/issues/1852#issuecomment-7413885988) adopts the [byte bound](https://github.com/realkarych/kora/issues/1852#issuecomment-7412134426) and 32 KiB receive limit. This record provides reproducible model evidence and cases for the future writer.

## Canonical byte bound

The bound applies to the bare typed observation with empty `resources` and `protected_paths`, `stop_reason: completed` and `termination: none`. The model and encoder inputs come from [LocalRuntime](../specs/protocols.md#local-runtime-issue-123) and the [revision-1 field domains](../specs/artifacts/CommandResult.md#1-payload-and-immutable-identity).

| Contribution | Upper bound in bytes |
|---|---:|
| Contents of `repo`: 4,096 UTF-8 bytes, at most doubled by escaping ASCII quote and backslash | 8,192 |
| Contents of `commit` and `base_commit`: two sets of 255 characters at up to four UTF-8 bytes each | 2,040 |
| Contents of both base64 tail strings: 5,464 characters per 4,096 decoded bytes | 10,928 |
| Remaining root syntax and fixed or bounded values (291), plus both stream objects (185 each) | 661 |
| Total | **21,821** |

The revision domain excludes control characters that would require six-byte escapes. The final line bounds independent field widths. A joint value can be smaller since the widest exit code and signal need not occur together, and each stream relates EOF to truncation. The upper bound leaves 10,947 bytes below the receive ceiling. Per-stream retained capture ceilings remain 64 MiB.

## Reproducible model vector

Use the fixed values below with [the existing runtime fixture](../../tests/plugins/runtime/local/test_command_observation.py) `test_maximal_observation_fits_its_answer_frame`.

- Set `repo` to 4,096 ASCII quotes and set each of `commit` and `base_commit` to 255 copies of U+1F600. Set `exit_code` to −255, `signal` to 255 and `duration_ms` to 2⁶³−1. Set `protection` to `unprotected`, `resource_set_digest` to null and `resource_protection` to `none`. Use the profile's empty lists and completed/none outcome.
- For each `CaptureFacts`, use 64 lowercase `f` digits after `sha256:` as the synthetic digest, `size` 67,108,864, `observed_bytes` 2⁶³−1, `eof` false, `truncated` true and 4,096 decoded bytes of value 255 as `tail`. Its JSON string has 5,461 underscores followed by `w==`. The synthetic stream facts exercise model encoding without a real capture.
- Encode `value.model_dump(mode="json")` with [`canonical_bytes`](../../src/kora/ir/vcs_ref_json.py). The exact body is **21,818 bytes** with digest `sha256:f44ca7d7cd7a6db6819f21b489880b897f9db824cc33e9e129c180419596f251`. Decoding with the existing typed model and re-encoding produces the same bytes. The [native response envelope](../../src/kora/plugins/runtime/local/channel.py) with 64 ASCII `r` characters as its request ID is 21,928 bytes. Neither the envelope nor transport framing belongs in the upload digest. The observation's padded URL-safe `tail` and the root's standard `tail_base64` use the same decoded bytes.
- To reproduce the independent-width bound with the same encoder, set the root's `repo`, `commit` and `base_commit` to empty strings, set both stream members to empty objects, and set `signal` to null. Encode this intermediate object and subtract four bytes for the two empty objects. It contributes 291 bytes. For one intermediate stream keep the same fixed fields except an empty `tail` string and `truncated: false`. It contributes 185 bytes. These intermediate objects count widths only.

## Writer acceptance vectors

The existing fixture and the model vector exercise the native value and encoder. These additional cases specify expected behavior for #1852 with its real custody, sealed request, early Worker progress and accepting writer. Exercise applicable acceptance, refusal, recovery and actual release on both metadata databases under their separately qualified authority. SQLite launch and custody evidence qualifies only its own installation.

| Input or fault | Required result |
|---|---|
| Original attested Worker, one completed native command, exact observation and separately staged empty stdout and stderr | One completed result with both distinct logical owner bindings, summary and frozen CEL projection. Both captures can share one physical address. |
| Missing or duplicate observation, wrong order, extra part, or evidence supplied to another upload variant | Refuse under the applicable closed multipart rules before result acceptance. A recover request with a following body also refuses. |
| Declared size 32,769, or an observation that sends 32,769 bytes under an in-limit declaration | Refuse the oversized receive before decoding. |
| In-limit observation with a wrong length or digest, or an alternate JSON spelling with its length and digest recomputed | Refuse. Test a duplicate member, trailing whitespace and a noncanonical base64 spelling with the same decoded tail. |
| Original digest and selectors on the right bearer but a different peer with no positive exchange proof | Refuse before evidence/body reads or new storage effects. |
| Correct bytes in a foreign stage, or fresh same-byte stages under the replacement grant after the original loses eligibility | Neither can create the first accepted result for the original command. |
| Mismatched committed handle/seal, or loss of current authority between detached comparison and the accepting writer | Refuse first acceptance. Existing cleanup owns the stages and unsettled effects. |
| The original exchange or launch witness is lost after detached comparison while the saved grant and other identities still match | Refuse at the accepting guard. Unchanged metadata cannot replace the current live proof. |
| Either capture's actual bytes or tail differ, or a fault interrupts before both owners can be adopted | No partial root, capture, summary or projection is accepted. The original staging lifetime still applies. |
| Commit succeeds, response is lost, both original stages and the checkpoint are then gone | The currently authorized Worker recovers the same saved descriptor and current availability using the original selectors and observation declaration. Recovery reads completion metadata without source resurrection, reacceptance or renewed authority. |
| After commit, changed original selector or observation declaration with equal root or capture bytes, or recovery by an unauthorized Worker | Refuse the conflicting binding or unauthorized read under the existing precedence. Return no saved descriptor to an unauthorized caller. |

The vectors exercise no broader command profile, alternate runtime, closure report or installed qualification.
