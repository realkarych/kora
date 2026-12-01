import asyncio
import re
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from scripts.ci.acquire import job_ledger, opened_budget
from scripts.ci.browser_system_packages import (
    CLEANUP_LIMITS,
    MANAGER_ENV,
    PACKAGE_LIMITS,
    PYTHON,
    ROOT,
    SUDO,
    SYSTEMD_RUN,
    AttemptLimits,
    AttemptWindow,
    BrowserPackagesRefused,
    OriginalService,
    Service,
    service_attempt,
)


@dataclass(frozen=True)
class QualificationOwner(OriginalService):
    receipt: Path

    async def settle(
        self, deadline: float, *, stage_cleanup_deadline: float | None = None
    ) -> None:
        await super().settle(deadline, stage_cleanup_deadline=stage_cleanup_deadline)
        self.receipt.write_text("settled\n", encoding="ascii")


@dataclass(frozen=True, kw_only=True)
class QualificationService(Service):
    worker: Path
    isolated: bool
    receipt: Path

    async def bind(
        self, client: asyncio.subprocess.Process, deadline: float
    ) -> OriginalService:
        original = await super().bind(client, deadline)
        return QualificationOwner(
            original.service, original.invocation, original.directory, self.receipt
        )

    async def launch(
        self,
        work: Sequence[str],
        window: AttemptWindow,
        *,
        gate_cutoff: float | None = None,
    ) -> asyncio.subprocess.Process:
        cutoff = window.start if gate_cutoff is None else min(window.start, gate_cutoff)
        isolation = "yes" if self.isolated else "no"
        async with asyncio.timeout_at(window.start):
            return await asyncio.create_subprocess_exec(
                SUDO,
                "-n",
                SYSTEMD_RUN,
                "--system",
                "--wait",
                "--pipe",
                "--quiet",
                "--expand-environment=no",
                f"--unit={self.name}",
                "--slice=system.slice",
                "--service-type=exec",
                f"--working-directory={ROOT}",
                "--property=ExitType=cgroup",
                "--property=RemainAfterExit=yes",
                "--property=KillMode=control-group",
                "--property=Restart=no",
                "--property=Delegate=no",
                f"--property=JobRunningTimeoutSec={self.limits.start:g}s",
                f"--property=TimeoutStartSec={self.limits.start:g}s",
                f"--property=TimeoutStopSec={self.limits.stop_phase:g}s",
                f"--property=RuntimeMaxSec={window.work:.6f}s",
                f"--property=PrivateNetwork={isolation}",
                PYTHON,
                "-I",
                str(self.worker),
                str(int(cutoff * 1_000_000_000)),
                *work,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                env=MANAGER_ENV,
            )


async def bounded_root(
    argument: Sequence[str], deadline: float, *, capture: bool = False
) -> bytes:
    duration = deadline - time.monotonic() - 1.0
    if duration <= 0:
        raise BrowserPackagesRefused("The prototype settlement budget expired.")
    async with asyncio.timeout_at(deadline):
        process = await asyncio.create_subprocess_exec(
            SUDO,
            "-n",
            "/usr/bin/timeout",
            "--kill-after=0.2s",
            f"{duration:.3f}s",
            *argument,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE if capture else asyncio.subprocess.DEVNULL,
        )
        output, _ = await process.communicate()
    if process.returncode != 0:
        raise BrowserPackagesRefused("A bounded prototype settlement command failed.")
    return output


async def clean_stage(root: Path, code: Path, receipt: Path, deadline: float) -> None:
    base = Service.new(CLEANUP_LIMITS)
    cleaned = receipt.with_name(".consume-clean")
    service = QualificationService(
        base.name,
        base.cgroup,
        base.limits,
        worker=code / "worker.py",
        isolated=True,
        receipt=receipt.with_name(".cleanup-settled"),
    )
    window = AttemptWindow.for_cleanup(deadline)
    result = await service_attempt(
        ("cleanup", str(root)), service, window, stage_cleanup=False
    )
    if not result or root.exists() or Path(f"{root}.apt").exists() or code.exists():
        raise BrowserPackagesRefused(
            "The private package stage remains after settlement."
        )
    cleaned.write_text("clean\n", encoding="ascii")


async def main(arguments: Sequence[str]) -> None:
    if len(arguments) != 4:
        raise ValueError("A mode, private root, unit and evidence path are required.")
    mode, root_name, unit, receipt_name = arguments
    if (
        mode not in {"prepare", "consume"}
        or re.fullmatch(
            r"/var/lib/kora-console-qualification\.[A-Za-z0-9]{8}", root_name
        )
        is None
        or re.fullmatch(r"kora-browser-packages-[a-f0-9]{32}\.service", unit) is None
    ):
        raise ValueError("Prototype generation arguments are invalid.")
    root = Path(root_name)
    code = Path(f"{root_name}.code")
    consume = mode == "consume"
    limits = PACKAGE_LIMITS if consume else AttemptLimits(5, 185, 5, 5, 5)
    receipt = Path(receipt_name)
    settled = receipt.with_name(f".{mode}-settled")
    undispatched = receipt.with_name(f".{mode}-undispatched")
    undispatched.write_text("undispatched\n", encoding="ascii")
    supervisor = QualificationService(
        unit,
        f"/system.slice/{unit}",
        limits,
        worker=code / "worker.py",
        isolated=consume,
        receipt=settled,
    )
    ledger = job_ledger()
    if ledger is None:
        raise ValueError("The runner acquisition ledger is absent.")
    budget = opened_budget(ledger)
    started = time.monotonic()
    try:
        cleanup_reserve = (
            CLEANUP_LIMITS.settle + CLEANUP_LIMITS.proof + CLEANUP_LIMITS.join
        )
        report_reserve = 2.0
        maximum = limits.settle + limits.proof + limits.join
        deadline = started + (
            budget.allowance(maximum, 0.0, "qualification") if consume else maximum
        )
        latest_settlement = deadline - limits.proof - limits.join
        if consume:
            latest_settlement -= cleanup_reserve + report_reserve
        window = AttemptWindow.allocate(limits.settle, latest_settlement, limits=limits)
        undispatched.unlink()
        try:
            succeeded = await service_attempt(
                (mode, str(root)), supervisor, window, stage_cleanup=False
            )
            finished = time.monotonic()
            if consume and succeeded:
                report = await bounded_root(
                    (
                        "/usr/bin/head",
                        "-c",
                        "65537",
                        str(root / "consumer-hosted.json"),
                    ),
                    deadline - cleanup_reserve,
                    capture=True,
                )
                if len(report) > 64 * 1024:
                    raise BrowserPackagesRefused(
                        "The prototype consumer report exceeded its bound."
                    )
                receipt.write_bytes(report)
        finally:
            if consume and settled.is_file():
                await clean_stage(root, code, receipt, deadline)
        sys.stdout.write(
            f"prototype_phase={mode} settled=1 "
            f"work_allowance_seconds={window.work:.3f} "
            f"phase_seconds={finished - started:.3f} "
            f"proof_cleanup_seconds={time.monotonic() - finished:.3f}\n"
        )
        if not succeeded:
            raise BrowserPackagesRefused(f"The settled {mode} service failed.")
    finally:
        if consume:
            budget.record()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
