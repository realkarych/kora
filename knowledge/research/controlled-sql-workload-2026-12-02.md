# Controlled SQL workload build source, 2026-12-02

The [owner's controlled SQL input decision](https://github.com/realkarych/kora/issues/2098#issuecomment-7353030919) pins SQLite 3.53.1 in the existing CPython 3.11.17 Linux x86-64 GNU build `20261013` for the [December workload](../specs/codex-git-sql-handoff.md#controlled-sql-workload).

| Source checked on 2026-12-02 | Matching identity |
| --- | --- |
| [kora Linux CPython pin at `59fc16e`](https://github.com/realkarych/kora/blob/59fc16e4e55a0b9a92b52c53602138db277a31bc/scripts/ci/acquire.py#L136-L141) and [upstream release `20261013`](https://github.com/astral-sh/python-build-standalone/releases/tag/20261013) | Archive `cpython-3.11.17+20261013-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz`, SHA-256 `3b8e5a248bcc351265ffe68f5e457668a2e09c99a47f81f658988c7d3d107522`. The release identifies source commit `9e40cba825ca0997a01cab9f60a0b15ffb976af2`. |
| [Upstream build input manifest at that source commit](https://github.com/astral-sh/python-build-standalone/blob/9e40cba825ca0997a01cab9f60a0b15ffb976af2/pythonbuild/downloads.json#L358-L370) | SQLite input `sqlite-autoconf-3530100.tar.gz`, manifest `actual_version` `3.53.1.0`, SHA-256 `83e6b2020a034e9a7ad4a72feea59e1ad52f162e09cbd26735a3ffb98359fc4f`. |
| [CPython 3.11 process CPU clock](https://docs.python.org/3.11/library/time.html#time.process_time_ns) | `process_time_ns()` returns integer nanoseconds for CPU time of the current process, using the user plus system clock. The method uses deltas. |

This source check establishes the selected build identity. In the work item 21 run, the trusted SQL operator verifies the acquired archive and records the observed linked SQLite version and the tool and snapshot digests on the qualified installation. SQL output, clock behavior on the selected host and the measured gain require that run.
