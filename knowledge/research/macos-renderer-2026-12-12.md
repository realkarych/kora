# Native macOS renderer observations, 12 December 2026

The [Mac budget decision](../specs/macos-renderer.md) keeps the growth allowance at 7,405,568 bytes. A maximum-size template exhausted the compiler before output. The evaluator completed its workload at the same allowance. **The working bound remains unproved.** The compiler case was exactly at the input ceiling. [Installed acceptance](https://github.com/realkarych/kora/issues/1640#issuecomment-7083258291) also requires a below-ceiling witness.

## Inputs and method

The host ran macOS 27.2.1 (26B131) with the Darwin 27.2.0 kernel on arm64 and 16,384-byte pages. The reference checkout was `cb9bb4ad76da1f5df6580658ce7c6841b549fd22`. The trials used unmodified development sources from `f712c5a13a96d616d04e5707e339de7ac3b12a01` for [#2020](https://github.com/realkarych/kora/issues/2020). They exercised the guarded compiler and evaluator through `render_case` in disposable processes. They did not run the Linux launcher, the installed adapter, Worker, API or any graph.

| Input | SHA-256 |
| --- | --- |
| uv CPython 3.11.17 executable | `595d73e8b246e5276a3ae0409de4d01dd59fd6ec5f3190cfe28e05bf2de4986f` |
| Jinja2 3.1.6 wheel | `85ece4451f492d0c13c5dd7c13a64681a86afae63a5f347908daf103ce6d2f67` |
| MarkupSafe 3.0.4 cp311 macOS arm64 wheel | `7d3391b2188d18737cb2fa147028b1096236eaa7e156446c650a489fa2cadc91` |
| Loaded build's MarkupSafe native extension file | `186c7bb559a694680d49b3e23f89b652b26d5643eff85b2608f8e0fde21c66a2` |
| `src/kora/executor/renderer_compiler.py` | `ee4e707b5d145555ead8cec7ed146d36f2c7c99ff4e662fff2367d8f93674d15` |
| `src/kora/executor/renderer_profile.py` | `b161fda5b88ec04cdafa22b01ea28e9508bed0ceb4d8941604b62a90ca40068a` |
| `src/kora/executor/renderer_child.py` | `d80f0fc527458dc3f158a69033be09b4d360ca6632b6c845b04ed04fc42e4d94` |
| `tests/fixtures/renderer_calibration/operations.json` | `4c97cb0e9a4ee6ce154151b106727110ec5a4fc41ec06a7a784e5b03c8e8dd57` |
| `tests/fixtures/renderer_calibration/workloads.json` | `523470a2238dfee51d1a6d01b86da8732366667f22bb4e37b424f3a81566ac39` |

uv 0.11.7 checked the two wheel hashes in an isolated target. Each fresh child ran with `-I -S -B` and an empty environment. The parent sampled its own child at synchronized boundaries with `/bin/ps -o vsz= -p PID`, converting KiB to bytes. Before importing the renderer or reading the request, the child set equal soft and hard `RLIMIT_AS` to the initial sample plus either 134,217,728 bytes for controls or 7,405,568 bytes for the constrained cases. It checked the limit again after rendering.

The rendering child had a 7-second alarm and soft/hard CPU limits of 2/3 seconds. Each `ps` sample had a 1-second timeout. The parent gave the final wait the remainder of an 8-second target with a minimum of 1 millisecond. Its blocking pipe reads had no parent deadline. These diagnostic settings carry no installed approval.

The child checked the operation projection and native escape implementation. The parent compared fixture hashes and used the development revision's `scripts/release/renderer_qualification_io.py` request encoding. The observer recorded virtual size at installation, around code compilation and first list materialization where reached, and at completion. Samples cannot establish a peak or credit for permanently unavailable memory.

## Exact workloads

Use UTF-8 without a BOM or final newline. The ordinary prompt is the following JSON string after decoding, with context `{"params":{"label":"β","checkout_ref":"refs/heads/main"},"inputs":{}}`. The expected 62 bytes replace only the interpolation with `β`.

```json
"Inspect “café” with {{ params.label }}.\nRecord \"checked\" and backslash \\."
```

For compilation, concatenate the following three strings with no separators. Repeat the middle string 256, 768 or 1,536 times. With `{"params":{"step":3},"inputs":{}}`, expect the prefix `compile:` followed by three times the repetition count in decimal.

```text
{%set accumulator=0%}{%set step=params.step%}
{%set accumulator=accumulator+step%}
compile:{{ accumulator }}
```

For the maximum case use 1,818 repetitions and insert 18 ASCII spaces immediately before the first `%}` in the opening string. The 65,536 bytes have SHA-256 `00c2375b8fd00a2e0f9cecaed37d6e74158cfb22effdb01c5b4128cc2ccbf96c`. Expect `compile:5454`.

For evaluation, replace N in `{"params":{"n":N},"inputs":{}}` with 8192, 32768 or 98304. The first template materializes integers. The second uses only 98304 and materializes strings. Expect the count, zero and the last index, for example `eval:98304:0:98303`.

```text
{%set kept=range(params.n)|list%}eval:{{ kept|length }}:{{ kept[0] }}:{{ kept[-1] }}
{%set kept=range(params.n)|map('string')|list%}eval:{{ kept|length }}:{{ kept[0] }}:{{ kept[-1] }}
```

## What ran

The [earlier mapping observation](https://github.com/realkarych/kora/issues/1640#issuecomment-7083447929) used 4 and 64 MiB. A separate exact-page check started at 500,535,885,824 bytes and reached 500,569,440,256 with a held 32 MiB private anonymous mapping. The next 16,384-byte mapping failed with `ENOMEM`. The original size returned after closure. Child and parent exited zero. This demonstrates that mapping boundary only.

The table gives absolute initial sizes and changes in bytes from each child's own start. The phase columns refer to compilation for the prompt and compiler cases and materialization for evaluator cases. Each rendering child exited zero and was reaped. The parent outcomes below describe the assertions over those results.

| Series | Input | Budget | Initial bytes | Before phase | After phase | Result |
| --- | --- | --- | ---: | ---: | ---: | --- |
| 1 | Ordinary | Control | 500536295424 | 5308416 | 5308416 | Exact |
| 1 | Compile 256 | Control | 500536426496 | 5308416 | 6356992 | Exact |
| 1 | Compile 768 | Control | 500535869440 | 5308416 | 7405568 | Exact |
| 1 | Compile 1536 | Control | 500535803904 | 6356992 | 9502720 | Exact |
| 1 | Integer 8192 | Control | 500535771136 | 5308416 | 5308416 | Exact |
| 1 | Integer 32768 | Control | 500535902208 | 5308416 | 5308416 | Exact |
| 1 | Integer 98304 | Control | 500535869440 | 5308416 | 7405568 | Exact |
| 2 | String 98304 | Control | 500536590336 | 5308416 | 11599872 | Exact |
| 2 | Ordinary | Constrained | 500535967744 | 5308416 | 5308416 | Exact |
| 2 | Compile 1536 | Constrained | 500536098816 | 6356992 | 7405568 | First fragment and 12 bytes |
| 3 | Maximum | Control | 500536000512 | 7405568 | 11845632 | Exact |
| 3 | Ordinary | Constrained | 500536164352 | 5308416 | 5308416 | Exact |
| 3 | Maximum | Constrained | 500536344576 | 7405568 | 7405568 | Compiler memory refusal, zero bytes |
| 3 | String 98304 | Constrained | 500536229888 | 5308416 | 7405568 | Exact |

1. **Exit 32.** The seven controls passed. Adding 2,097,152 bytes to the ordinary observation gave 7,405,568. The highest integer evaluation reached exactly that lower bound. No interval remained strictly below the smaller of the two phase highs.
2. **Exit 1.** With the string workload added, the constrained compiler still produced output. Only status, first fragment and size were checked for this unexpected success. The parent stopped before constrained evaluation.
3. **Exit 1.** The maximum case reported `RenderMemoryRefusal` in compilation before any fragment. The evaluator reached the ceiling but returned all 18 expected bytes. The parent stopped there. No further budget was tried.

## Conditional evaluation case

The [approved plan](https://github.com/realkarych/kora/issues/2260) permits one conditional case. **It has not run.** The three lines are the 127-byte template, 33-byte context and 16-byte control result.

```text
{%set kept=range(params.n)|map('string')|map('center',4096)|list%}eval:{{ kept|length }}:{{ kept[0]|trim }}:{{ kept[-1]|trim }}
{"params":{"n":4096},"inputs":{}}
eval:4096:0:4095
```

The operation table admits these operations and the range is below Jinja's 100,000-item limit. The two maps are lazy. Before the first output, completing the list on this interpreter requires 4,096 distinct ASCII strings of 4,096 characters each. Their simultaneous payload alone needs at least 16,777,216 bytes, excluding headers, list storage and temporaries.

To establish exhaustion from the [working bound](../specs/macos-renderer.md#reusable-memory), require R + 7,405,568 < 16,777,216. This requires R below 9,371,648 bytes, at most 571 whole 16,384-byte pages. No available observation establishes that bound. Alternatively, demonstrate a real allocation control covering the payload with a strictly smaller simultaneous allowance.

Keep the case closed until that proof and the other work limits are checked. Require exact control output, then actual allocation refusal in the first materialization before any fragment with zero output. Distinguish the allocation from CPU, deadline, validation and transport failures. Stop on any different outcome without tuning. This local case cannot replace the installed checks on both real roles.
