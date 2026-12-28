# Attempt trace capture

The [capture protocol](../src/kora/protocols/attempt_trace.py) describes optional evidence from one physical attempt. Capture and delivery are separate from the [result and session pair](execution.md#attempts). A trace cannot satisfy result validation, prove provider activity, change usage or release a grant. Personal and team workers scope the observer to one invocation. Codex starts observation at the turn request and binds buffered notifications to the confirmed thread and turn. Pi and Claude Code observe stdout before result parsing. The local HTTPS worker also captures Git worktree attempts. Personal worktrees keep capture disabled.

## Selected events

Feed [HarnessTrace](../src/kora/plugins/harness/attempt_trace.py) the selected events before parsing a candidate or checking its output schema. Bind Codex to the confirmed thread and turn. Match Pi's assistant provider, API and model to the selected personal or team profile. Preserve the exact visible candidate text, including whitespace and malformed JSON. Candidate indices and retained turn sequences start at zero. Pair tool exchanges by call ID and record an incomplete exchange as a gap.

Use completed items, including Codex terminal summaries and Pi message ends. A repeated Codex summary with the same ID and text contributes one candidate. A changed summary preserves the final parse input and marks a gap. The format does not encode which of several candidates the parser selected. A parse or schema diagnosis links to candidate zero only when exactly one candidate was captured without gaps. Multiple candidates, missing output and other uncertain selections leave the validation index null. Deltas alone cannot establish a candidate. Exclude private reasoning, instructions from profiles, tool arguments, process streams, error details and authentication records. The [attached Docker observer](../src/kora/plugins/runtime/docker/attempt_trace.py) takes demultiplexed frames from the existing attachment, ignores stderr and reconstructs stdout lines across arbitrary frame boundaries. The [Claude Code CLI reader](../src/kora/plugins/harness/claude/personal_stream.py) supplies assistant messages, tool exchanges with native timestamps and the terminal result. Preserve the CLI’s result text. If Claude supplies only a structured object, use its canonical JSON. Attached Claude sessions use the same CLI reader so synthetic API failures stay out of the trace and raw frames cannot duplicate events. The separate SDK adapter does not capture Claude traces.

The [masker](../src/kora/protocols/attempt_trace_masking.py) checks each field through its end, with overlap for registered spellings and the [shared credential patterns](../src/kora/protocols/secret_patterns.py). A match replaces the entire field with the redaction marker before its retained prefix can leave the writer. Reject unsafe metadata, malformed UTF-8 and any detected unmasked content on ingest. Detection cannot identify every possible secret. Keep all evidence out of diagnostics and public events.

## Immutable bytes and page reads

The default 262,144-byte limit includes framing and both offset tables. The writer reserves space for candidates ahead of other turns. Source bytes count observed UTF-8 text once, including omitted records. The header records that total across all turns. For raw output, sum the original lengths of candidate frames, including clipped text. If a whole candidate was dropped, the format cannot separate its length from other omitted records, so the raw source count is null. Retained bytes count stored text once, including mask replacements. The index size counts the complete blob. Masking and truncation are independent. For a nonempty section, masked takes precedence over truncated, then present. An empty section is unavailable.

All integers use unsigned big-endian encoding. The payload begins with ASCII `attempt-trace/1` and LF.

| Part | Layout |
| --- | --- |
| Header | One flag byte, eight bytes for source size, four each for turn and candidate counts |
| Flags | Bit 0 records a gap, bit 1 an omitted record, bit 2 an omitted candidate. Missing tool pairs also imply gaps. |
| Turn table | One four-byte absolute frame offset per turn |
| Candidate table | One four-byte absolute offset per candidate pointing at the same frame as its turn |
| Frame | Two bytes for metadata length, four for retained text length, compact closed JSON metadata, then UTF-8 text |

Verify the SHA-256 digest, frame bounds, canonical metadata, contiguous indices, counters and secret scan before staging. Keep the resulting trusted `TraceIndex` with the exact accepted storage version and digest. It contains the summary and one SHA-256 hash per 8 KiB block. The [database receipt](data.md#attempt-evidence) stores these hashes and the reference. A missing or inconsistent receipt for a present payload fails the read. Never trust block hashes supplied by a worker. A page authenticates the header block and checks the source size and both counts against the receipt before using either offset table. A raw offset must lead to a candidate frame. The reader caches verified blocks for that page and fetches only the ranges needed for the header, offsets and selected frames. A short or changed read fails verification.

The continuation encodes a row and a byte position inside its text. Resume oversized turns with the same sequence and raw chunks with the same candidate index. Page splits alone do not mark capture as truncated. The reader requires room for at least one four-byte scalar and reserves space for JSON escaping. The HTTP boundary applies its own tighter minimum and response budget. Sign the continuation with a server key and the reader, route, namespace, run, attempt, view and evidence digest. A cursor grants no authority.

## Worker handoff

Follow the [server-first rollout](execution.md#attempts). Legacy workers can omit the offer and run without capture on an upgraded server. New HTTP workers send `attempt_trace_version` on seal. An older server rejects unknown fields, so upgrade every server before enabling any new worker.

The [worker models](../src/kora/models/team_http_worker.py) omit optional fields on legacy traffic. An offering worker and accepting server exchange `attempt_trace_version` on seal. Only a matching response allows the worker to add the version and a canonical Base64 attachment with its format and digest to completion. The worker attachment is capped at 256 KiB decoded. Omit it if validation fails or the full encoded completion exceeds 5 MiB plus 64 KiB. Completion still requires exactly one outcome.

The server excludes both blind experiment arms at seal and completion. It checks [live execution authority](trust.md#attempt-trace-access) even on failed outcomes. It stages verified bytes against the original sealed request and commits their reference together with the accepted outcome. A rejected attachment or failed trace write leaves the ordinary settlement path available. Observe the [Docker closure requirements](execution.md#docker-worker-closure-contract). Require same-namespace result access and the earlier of the producing run's transcript and artifact cutoffs before and after every read, including failed attempts. Check the live credential again after storage I/O.

The server allows up to two seconds for the initial authority checks. Once they pass, personal trace storage can use the rest of the worker's read budget, measured from the start of those checks. It reserves three seconds before the lease or attempt deadline, whichever comes first, for settling the outcome. Team workers retain the two-second limit for the combined checks and write.
