# Trust and permissions

## Who may act?

ADR-0011 makes a namespace the unit of access. Scope every resource lookup to its namespace and the caller's current principal, including a lookup by an opaque ID. A user token, a console session, a worker identity and an attempt grant authorize different actions. Verify the exact operation and current ownership on every mutation. Authenticate before exposing a receipt or sensitive input.

The installed [static token provider](../src/kora/plugins/authentication/) and [console session routes](../src/kora/api/console_routes.py) are the local baseline. Keep login links short-lived and single use. A browser session must preserve the original access limits, support logout and reject unauthorized cross-site mutations. The intended team path adds OpenID Connect. See [the sign-in decision](README.md#decisions-to-confirm).

## Running candidate work

Repository contents, prompts, model output and tool requests are untrusted. ADR-0009 keeps target repository configuration disabled by default. Review and explicitly authorize any broader trust. A node can narrow permissions inherited from the deployment, graph and preset. A denial at any layer applies. Allowing a tool by name does not authorize every argument. Refuse a request when the selected harness or runtime cannot enforce the effective policy.

ADR-0016 puts lifecycle decisions in a trusted supervisor. Run candidate code and checks under the selected execution boundary. Preserve the verified source revision of protected checks. A candidate's own description of successful tests is narrative. The supervisor and control plane own evidence. Check the actual process group and storage owners before releasing authority. A local process boundary by itself does not prove isolation from hostile code.

ADR-0023 limits credentials by purpose, phase, destination and repository. Keep signing material and publication authority out of the candidate process. Resolve references through the appropriate provider, supply only the required values during the authorized operation and revoke or retire them on exit. Do not include secret values or derived secret fingerprints in graph documents, request identity, visible artifacts or diagnostics.

### Shell policy input

The [policy test](../tests/plugins/policy/test_tool_policy_layers.py) reads the following canonical set of first words. The [policy provider](../src/kora/plugins/policy/) must apply the same restrictions even when a shell request is allowed in general.

- a first word whose case-folded basename is a shell (`sh`, `bash`, `zsh`, `dash`, `ksh`, `fish`, `csh`, `tcsh`, `ash`, `mksh`, with an optional `r` prefix and version suffix, such as `rbash` or `zsh-5.9`), a builtin that evaluates an argument such as an array subscript (`let`, `declare`, `typeset`, `local`, `export`, `readonly`, `read`, `printf`, `print`, `unset`, `test`, `[`, `mapfile`, `readarray`, `wait`, `getopts`, `integer`, `float`, `vared`, `exit`, `return`, `shift`, `break`, `continue`, `logout`, `bye`, `compgen`, `complete`, `ulimit`, `jobs`), a wrapper or launcher (`env`, `xargs`, `eval`, `exec`, `source`, `.`, `command`, `builtin`, `sudo`, `doas`, `nohup`, `timeout`, `nice`, `time`, `stdbuf`, `setsid`, `busybox`, `awk` with an optional `g`, `m` or `n` prefix, `osascript`, `uv`, `uvx`, `npx`, `bunx`, `pnpm`, `poetry`, `watch`, `caffeinate`, `arch`, `script`, `flock`, `chroot`, `ionice`, `taskset`, `chrt`, `unbuffer`, `parallel`, `su`, `runuser`, `strace`, `ltrace`, `gdb`, `ssh`, `tmux`, `screen`, `nix-shell`), `apply_patch` or `applypatch`, a reserved word or modifier (`!`, `coproc`, `trap`, `noglob`, `nocorrect`, `if`, `while`, `until`, `for`, `case`, `select`, `function`, `then`, `do`, `[[`, `repeat`, `foreach`), or starts with `python`, `pypy`, `perl`, `ruby`, `node`, `bun`, `deno`, `php`, `lua`, `tclsh` or `pwsh`.

## Approving the actual result

ADR-0008 binds a request to the reviewed commit, the bundle version and the digests of the facts under review. Show the source of each check, its protected inputs and any missing coverage. Keep generated explanations separate from verified facts. An agent cannot write its own authoritative verdict.

A response referring to different facts cannot authorize publication. Reject it and leave the matching request pending. If the branch head moves, invalidate the old request and fail the approval node. Regenerate the candidate evidence through the producing path. An approval retry alone cannot legitimize a changed patch. Recheck the approved head before starting downstream work. Ignore a duplicate response without repeating publication.

ADR-0025 distinguishes notification from approval. VCS reviewer requests depend on provider support and validated recipient IDs. An empty recipient list leaves host routing alone. Report notification failures without turning them into a rejection, a permission grant or a failure of the completed work.

## Threat scenarios and controls

| ID | Affected boundary | Required result |
| --- | --- | --- |
| TM-01 | Identity and namespace | Reject cross-namespace access, confused principal types and obsolete worker grants |
| TM-02 | Webhooks and browser sessions | Authenticate deliveries, constrain replay and require the intended browser origin for mutations |
| TM-03 | Tools, checkout and protected checks | Apply the effective policy and verify the protected source before trusting a check |
| TM-04 | Graph parsing and evaluation | Treat documents as bounded data. Constrain schemas, references, templates, expression cost and output |
| TM-05 | Candidate and supervisor | Keep lifecycle and publication authority separate. Verify process termination and the actual checkout |
| TM-06 | Secrets and outbound calls | Limit destinations, credentials, payloads and redirect behavior to the selected integration |
| TM-07 | Transcripts, projections and UI | Authorize each content read, render untrusted content safely and keep it out of diagnostic fields |
| TM-08 | Evidence and reviewer | Bind approval to independently collected facts and the current revision |
| TM-09 | Delayed work and recovery | Check the grant, deadline, observation identity and execution status before applying late results |
| TM-10 | Capacity and release | Bound queue, expansion, concurrent reads, temporary storage and retained work. Account until release is verified |
| TM-11 | Storage identity | Bind named content to the exact store, immutable version and owner. Refuse alias substitution and changed replay |
| TM-12 | Supply chain, installation and CI | Use trusted check selection, pinned inputs and verified distribution identity. Do not execute proposed agent instructions as review authority |

### Installed execution

Verify the selected installation, native artifacts and actual inputs of the running process. An archive digest alone cannot establish which files or database the process opened. The trusted generation, live worker binding and committed grant must agree before execution. A copied fixture or an isolated registration check does not qualify the private Mac installation. Use [installation checks](../src/kora/standalone/agent_installation.py), the [private worker channel](../src/kora/standalone/private_worker_unix.py) and [SQLite binding](../src/kora/sqlite/) for the exact platform rules.

### Diagnostics

Operational logs, durable events and retained payloads have separate owners. Use [structured diagnostics](../src/kora/observability/) with safe, bounded event names, levels, codes and verified correlation fields. Keep raw prompts, tool arguments, transcript text, credentials, local paths and arbitrary exception details out of logs. DEBUG has the same content limits. Redaction of known secrets alone cannot make arbitrary user content safe.

Bound queues and writes, account for drops and preserve the ability to stop the sink. Diagnostic failure must not block scheduling, confer authority or change the result of an operation. Loggers belong to their component. Entry points own configuration. Keep CLI and MCP stdout usable by their clients. Test failure behavior at the actual process or runtime boundary before claiming isolation.
