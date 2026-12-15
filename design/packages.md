# Package dependencies

This is the direct import table for [ADR-0026](architecture.md#import-boundaries). Names are relative to [src/kora](../src/kora/). A reserved package name describes allowed dependencies if present. Check the tree for the actual implementation. The table and the [import checker](../tests/architecture/test_import_layers.py) must agree.

## Package layers

| Package | Responsibility | May import |
| --- | --- | --- |
| `kora` | Package root | — |
| `observability` | Logging and diagnostics | — |
| `cel` | Parse and check expressions | `observability` |
| `ir` | Graph documents, validation and shared types | `cel`, `observability` |
| `protocols` | Provider contracts and wire records | `ir`, `observability` |
| `models` | API models | `ir`, `protocols`, `observability` |
| `client` | Shared HTTP client | `models`, `protocols`, `ir`, `observability` |
| `executor` | Version control plan execution | `protocols`, `ir`, `observability` |
| `runner` | Supervision, journal and control channel | `executor`, `protocols`, `ir`, `observability` |
| `sqlite` | Installed SQLite binding | None |
| `db` | Persistence, queries and migrations | `ir`, `observability`, `sqlite` |
| `cel_eval` | Execute checked expressions | `cel`, `ir`, `observability` |
| `engine` | Transactional transitions and recovery | `db`, `cel_eval`, `protocols`, `ir`, `observability` |
| `api` | HTTP operations | `engine`, `db`, `models`, `cel_eval`, `cel`, `protocols`, `ir`, `observability` |
| `scheduler` | Scheduling and admission | `engine`, `db`, `cel_eval`, `protocols`, `ir`, `observability` |
| `worker` | Claims and result submission | `client`, `executor`, `models`, `protocols`, `ir`, `observability` |
| `dsl` | Authoring and compilation | `cel`, `protocols`, `ir`, `observability` |
| `cli` | Command line | `client`, `models`, `dsl`, `cel`, `protocols`, `ir`, `observability` |
| `mcp` | Shared agent operations | `client`, `models`, `protocols`, `ir`, `observability` |
| `mcp.stdio` | Local file and stdio transport | `mcp`, `client`, `models`, `dsl`, `cel`, `protocols`, `ir`, `observability` |
| `plugins.runtime` | Runtime providers | `plugins.harness`, `runner`, `executor`, `protocols`, `ir`, `observability` |
| `plugins.harness` | Agent adapters | `runner`, `executor`, `protocols`, `ir`, `observability` |
| `plugins.vcs` | Code hosts and Git | `executor`, `protocols`, `ir`, `observability` |
| `plugins.policy`, `plugins.secrets` | Policy and secret providers | `protocols`, `ir`, `observability` |
| `plugins.authentication`, `plugins.approval` | Providers with metadata access | `db`, `protocols`, `ir`, `observability` |
| `plugins.sensor`, `plugins.artifact_type`, `plugins.exporter` | Providers without metadata access | `protocols`, `ir`, `observability` |
| `plugins.storage` | Artifact storage | `protocols`, `ir`, `observability`, `sqlite` |
