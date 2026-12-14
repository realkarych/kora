# Original Seal vectors for December SQL commands

These synthetic vectors exercise the [saved receipt](../execution-request.md#original-sql-command-seal-receipt), [service replay](../api-and-agent-surface.md#december-sql-command-seal-response) and [private proof](../protocols.md#december-sql-command-seal-proof). Use the canonical UTF-8 JSON within each block without a BOM or final newline. The hashes and native identities are fixture values. The owning implementations still have to produce and verify actual COMMIT, authority and release evidence.

## Original baseline

Use the exact 2,792-byte request and the 58-byte `target.json` from the [baseline v4 vectors](execution-request-v4.md#canonical-identities). The original accepted Target artifact version ends in `FB3`. Preparation `01ARZ3NDEKTSV4RRFFQ69G5FB5` at generation `8`, under original epoch `1`, completed with `target` from ready row `01ARZ3NDEKTSV4RRFFQ69G5FB6`. The original guarded Seal binds that row to the sealed owner `(01ARZ3NDEKTSV4RRFFQ69G5FB2, target)`.

### Saved receipt

```json
{"attempt_id":"01ARZ3NDEKTSV4RRFFQ69G5FB2","inputs":[{"input_name":"target","ready_input_id":"01ARZ3NDEKTSV4RRFFQ69G5FB6"}],"lease_epoch":1,"preparation_generation":8,"preparation_id":"01ARZ3NDEKTSV4RRFFQ69G5FB5","version":1}
```

### Authorized service response

```json
{"command_inputs":{"attempt_id":"01ARZ3NDEKTSV4RRFFQ69G5FB2","inputs":[{"input_name":"target","ready_input_id":"01ARZ3NDEKTSV4RRFFQ69G5FB6"}],"lease_epoch":1,"preparation_generation":8,"preparation_id":"01ARZ3NDEKTSV4RRFFQ69G5FB5","version":1},"digest":"sha256:c9a4b866cd0748b48ca6e56ae3f60cf4d31e05ec005d2edddbf818cd802cc1c6","payload_state":"present","policy_revision":7,"retention_class":"artifact_payloads","storage_ref":{"address":{"payload_digest":"sha256:c9a4b866cd0748b48ca6e56ae3f60cf4d31e05ec005d2edddbf818cd802cc1c6","storage_identity":{"store_id":"sql-fixture","version":1},"version":1},"object_incarnation":"sql-fixture","total_size":2792,"version":1},"version":1}
```

### Native proof and section header

```json
{"branch":"codex_git_sql_command","command_inputs":{"attempt_id":"01ARZ3NDEKTSV4RRFFQ69G5FB2","inputs":[{"input_name":"target","ready_input_id":"01ARZ3NDEKTSV4RRFFQ69G5FB6"}],"lease_epoch":1,"preparation_generation":8,"preparation_id":"01ARZ3NDEKTSV4RRFFQ69G5FB5","version":1},"first_grant_record_sha256":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","format":"kora.local.ordinary-seal-proof/3","launch_nonce":"00000000000000000000000000000001","policy_revision":7,"request_digest":"sha256:c9a4b866cd0748b48ca6e56ae3f60cf4d31e05ec005d2edddbf818cd802cc1c6","request_size":2792}
```

Use the following section header with the exact proof above and the [Workload fixture](#workload-fixture). Section sizes and bare hashes cover the exact two independent byte streams. The frame's type and length prefix are outside the header JSON.

```json
{"op":"accept_ordinary_sealed_workload","request_id":"baseline-seal-1","sections":[{"length":597,"name":"seal_proof","sha256":"093efc52f494b2d2c0ee2d4e2cd36c6e3741b5cef9c717a38c17d0263b8c5df5"},{"length":4527,"name":"workload","sha256":"9c63555b5db29a167923f1c559e043d734b5ef4e01721809b59a5b7342aa55d8"}]}
```

| Canonical value | Bytes | SHA-256 |
| --- | ---: | --- |
| Saved receipt | 225 | `37a3a5c24de7ac4f71750655b59e1a0deebc0e433fe2a49d2a61e0bf24bb5d4a` |
| Service response, request present | 677 | `bcc657d35ed2ac9d7548f39836a1eb9371d422c15c0422e7825c82d240483390` |
| Service response, request expired | 677 | `72ad64fcbf49c513a2123f6fae7c3aab4b4db5a27cf70fb04b6807d57725aeb0` |
| Original proof | 597 | `093efc52f494b2d2c0ee2d4e2cd36c6e3741b5cef9c717a38c17d0263b8c5df5` |
| Workload fixture | 4527 | `9c63555b5db29a167923f1c559e043d734b5ef4e01721809b59a5b7342aa55d8` |
| Section header | 305 | `fefe6879504e84c6407b2780da3edc71df0b11c5cebf027f6a06ff781b10b059` |

### Workload fixture

Replace the JSON string value `"BASELINE_V4"` below with the original full JSON object from [the v4 baseline request](execution-request-v4.md#full-request). Encode the complete object with the shared canonical encoder. The checkout, process and other runtime facts are synthetic for the section framing vector. The `inputs` member uses the #106 design shape and requires the qualified implementation for a real receiver.

```json
{"attempt_id":"01ARZ3NDEKTSV4RRFFQ69G5FB2","checkout":{"attempt_id":"01ARZ3NDEKTSV4RRFFQ69G5FB2","base_commit":"abcdef1234567890abcdef1234567890abcdef12","branch":null,"commit":"abcdef1234567890abcdef1234567890abcdef12","repo":"/examples/sql-baseline","root":"/examples/sql-baseline"},"checkout_request":{"branch":"baseline","pinned":{"base_commit":"abcdef1234567890abcdef1234567890abcdef12","commit":"abcdef1234567890abcdef1234567890abcdef12"},"protected_paths":["Makefile","tests/**"],"repo":"dwh/etl","rev":"abcdef1234567890abcdef1234567890abcdef12"},"deadline":{"at":"2026-01-01T01:00:00.000000Z","clock_uncertainty":"PT0.250001S","grace":"PT30S","scope_id":"01ARZ3NDEKTSV4RRFFQ69G5FB2","scope_kind":"attempt"},"dispatcher_id":"sql-fixture-dispatcher","dispatcher_process":{"boot_id":"sql-fixture-boot","host_id":"sql-fixture-host","leads_group":true,"pid":300,"pid_namespace":"sql-fixture-pidns","start_time":100},"env":{"ETL_ENV":"dev"},"execution_domain_id":"sql-fixture-domain","execution_request":"BASELINE_V4","execution_request_digest":"sha256:c9a4b866cd0748b48ca6e56ae3f60cf4d31e05ec005d2edddbf818cd802cc1c6","harness_credentials":{},"inputs":[{"absent":false,"name":"target.json","sha256":"sha256:d90a7f2ef657a5cfc58c8c4d3dba0a1888de6f360959fbb2d7e532a027b0eaed","size":58}],"kind":"command","limits":{"stall_after_us":"900000000","timeout":"1h"},"plan_executor":"runner","publish":null,"resolved_config":{"cmd":["etl","dev-run","--task","hub-minute","--json=out.json"],"env":{"ETL_ENV":"dev"},"output_file":"out.json","workspace":{"repo":"dwh/etl","rev":"abcdef1234567890abcdef1234567890abcdef12"}},"resources":[],"secret_refs":{},"session_spec":null,"workspace":{"host_path":"/examples/sql-baseline","root":"/examples/sql-baseline"}}
```

## Original-owner and replay cases

| Change or observed loss | Exact comparison and expected result in the owning implementation |
| --- | --- |
| Original first acceptance with current guards | Commit the given receipt once with the exact ready-to-sealed association. Release the original reservation once. Return the given present response. |
| Same `target.json` bytes with foreign ready row | Replace only the ready ID ending in `FB6` with `01ARZ3NDEKTSV4RRFFQ69G5FB7`. The request and file digests stay equal. The resulting 225-byte claim of lineage hashes to `0fa93878f0f1f9cb4e35e3b143ee81c7058a46eea013ec27b586b6d68f437cdc`. Refuse the changed owner at first Seal or held use. Preserve original ownership and charges for their own settlement. |
| First service reply lost after COMMIT, accepted stage removed | Under current authorization replay the original canonical inline request or its exact consumed upload reference. Return the saved receipt, original policy and descriptor without another write or source read. When the request expires, change only `payload_state` to `expired` in the example response. A new byte-bearing use checks each exact retained owner and refuses unavailable bytes. |
| Original positive native reply lost with owners still live | On the original authenticated scope look up `baseline-seal-1` with both exact complete streams and the header's two length/hash pairs. Recover `{"request_id":"baseline-seal-1","result":"accepted","value":{}}` without a second dispatch. A different request ID is ineligible for that lookup. |
| Original native exchange definitively settled before admission | Look up the recorded `baseline-seal-1` negative with the same complete pair. An eligible one-time continuation uses, for example, `baseline-seal-2` on the same authenticated connection under the ordinary checks. An unknown outcome preserves the fence. |
| Native lookup replaces the ready ID with the equal-byte foreign row | The 597-byte proof with the changed ready ID hashes to `6089526b027c584599ad338026c3464664a3f8bcbfeb6d5516db74bf0bbebeb2`. Even with that valid new section hash, the lookup differs from the frozen pair under `baseline-seal-1` and refuses. |
| Wrong profile on otherwise valid section framing | Send the publisher-profile proof below with its own length/hash and the same Workload fixture under the selected SQL command's ordinary operation. Refuse the profile at semantic comparison before useful preparation. |

The wrong-profile proof is 465 bytes with SHA-256 `9799d12e7a2634232d7d4f079a4ab7b10fd33816f4781fe5429e9067dc9190ce`.

```json
{"branch":"codex_git_implement","first_grant_record_sha256":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","format":"kora.local.ordinary-seal-proof/2","launch_nonce":"00000000000000000000000000000001","policy_revision":7,"publication":{"binding":"sql-fixture-publisher","binding_revision":3,"credential_mode":"local_credential_free"},"request_digest":"sha256:c9a4b866cd0748b48ca6e56ae3f60cf4d31e05ec005d2edddbf818cd802cc1c6","request_size":2792}
```

## Width and first excess

The largest pinned inventory is `attempt.accept`, with `change`, `metrics`, `hypothesis` in that order. The other three-file declaration, `attempt.equivalence`, uses shorter names. The width vector uses each integer domain's widest spelling. Actual eligibility still requires the matched original facts.

```json
{"attempt_id":"7ZZZZZZZZZZZZZZZZZZZZZZZZQ","inputs":[{"input_name":"change","ready_input_id":"7ZZZZZZZZZZZZZZZZZZZZZZZZS"},{"input_name":"metrics","ready_input_id":"7ZZZZZZZZZZZZZZZZZZZZZZZZT"},{"input_name":"hypothesis","ready_input_id":"7ZZZZZZZZZZZZZZZZZZZZZZZZV"}],"lease_epoch":9223372036854775807,"preparation_generation":9223372036854775807,"preparation_id":"7ZZZZZZZZZZZZZZZZZZZZZZZZR","version":1}
```

For the wide proof use this receipt in the baseline proof. Set `policy_revision` to `9223372036854775807` and `request_size` to `1048576`. Keep the original digest and nonce widths. For the wide response use this receipt in the service response and use the same widest policy revision. Set `payload_state` to `expiring`, set `storage_ref.total_size` to `1048576`, and replace `store_id` and `object_incarnation` with 256 decoded backslashes each. The counted upper widths include both identifiers after escaping.

| Canonical value | Bytes | SHA-256 |
| --- | ---: | --- |
| Wide receipt | 406 | `c41536a14f3db939d03a18633e4ff6ea443b67ce9a9f71552f5fc3d6e688190a` |
| Wide proof | 799 | `712980595367d460967f1d5417bb634b9d98b81a8cad54e317c7c99b7bd92eaf` |
| Wide service response with the current closed ContentRef | 1882 | `2b6527d850dee9b41c328108218050db54d2f40329b5844194fd5b46599a6ff7` |

The width vector with original epoch `1` gives 388 receipt bytes and 781 proof bytes. The wider epoch encoding protects admission while the verifier compares the actual original grant. The unchanged descriptor cap is 16,384 bytes. The worst-case service additions occupy 462 bytes, so a transport that reserves the entire descriptor allowance has a 16,846-byte compact response allowance.

| Boundary | First excess or incompatible shape | Expected result |
| --- | --- | --- |
| Saved receipt, 406 bytes | Change `hypothesis` to `hypothesiss` in the wide receipt. The result is 407 bytes. | Refuse before transfer from native storage. The wrong pinned name also fails the logical inventory check. A fourth, duplicate, absent or reordered entry refuses even below the byte cap. |
| Request object, 1 MiB and depth 16 | A body of 1,048,577 bytes or at depth 17. | Reject at existing object admission. |
| Ordinary section header, 8 KiB | A header of 8,193 bytes. | Refuse before section allocation. |
| Proof section, 1,024 bytes | A declared proof of 1,025 bytes. | Refuse before Workload allocation. The valid pinned proof shape is bounded by 799 bytes. |
| Workload section, 12 MiB and depth 18 | A declared Workload of 12,582,913 bytes or a verified JSON section at depth 19. | Refuse at header admission for size, or at strict decode for depth, before preparation. |
| Request descriptor, 16 KiB | A descriptor over 16,384 bytes. | The separate descriptor check refuses. The current closed v4 descriptor in the wide service vector is 1,420 bytes. |
