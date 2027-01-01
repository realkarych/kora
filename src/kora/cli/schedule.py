from collections.abc import Mapping
from typing import NoReturn
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import ValidationError

from kora.cli.app import CLI_COMPONENT
from kora.cli.graphs import report
from kora.cli.output import invalid_argument
from kora.cli.parameters import (
    NumericParameterError,
    ParameterSyntaxError,
    trigger_parameters,
)
from kora.client.operations import response_document
from kora.client.settings import (
    CLI_CREDENTIAL_VARIABLE,
    NAMESPACE_VARIABLE,
    read_client_settings,
    read_namespace,
)
from kora.client.transport import ScheduleResult
from kora.models.schedules import ScheduleCommand
from kora.observability import CATALOG, EventSpec, FieldKind, Level, ProcessDiagnostics

FINISHED = CATALOG.register(
    EventSpec(
        "cli.schedule.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora schedule finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)


def summary(result: ScheduleResult, action: str) -> str:
    if not result.response.items:
        return "No cron schedule." if action == "show" else "Cron schedule updated."
    item = result.response.items[0]
    next_fire = (
        "paused"
        if item.next_fire_at is None
        else f"next {item.next_fire_at.isoformat()}"
    )
    policy = item.misfire
    if policy == "skip":
        policy = f"skip after {item.misfire_grace_seconds}s or the next occurrence"
    text = f"{item.graph_version} {item.cron} {item.timezone}, {policy}, {next_fire}"
    if item.last is not None:
        last = item.last
        detail = last.run_id if last.outcome == "accepted" else last.reason
        text += f"\nLast occurrence  {last.outcome}"
        if detail is not None:
            text += f" {detail}"
        text += (
            f"\n  Scheduled  {last.scheduled_at.isoformat()}"
            f"\n  Observed   {last.at.isoformat()}"
        )
    return text


def _invalid_timezone(as_json: bool) -> NoReturn:
    invalid_argument(
        "invalid --timezone (expected an IANA time zone)",
        as_json,
        details={
            "field_path": "timezone",
            "rule": "invalid_timezone",
            "expected": "valid IANA timezone",
        },
    )


def schedule_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    namespace: str | None,
    action: str,
    graph: str,
    fields: dict[str, str | None],
    params: tuple[str, ...],
    as_json: bool,
) -> None:
    async def call() -> ScheduleResult:
        if action == "set":
            missing = [
                "--" + name.replace("_", "-")
                for name in ("graph_version", "cron", "timezone")
                if fields[name] is None
            ]
            if missing:
                invalid_argument(f"schedule set requires {', '.join(missing)}", as_json)
        options: dict[str, str | int] = {
            k: v for k, v in fields.items() if v is not None
        }
        grace = fields["misfire_grace_seconds"]
        if grace and grace.isascii() and grace.isdecimal() and len(grace) <= 5:
            options["misfire_grace_seconds"] = int(grace)
        try:
            command = ScheduleCommand.model_validate(
                {
                    "namespace": namespace
                    if namespace is not None
                    else environment.get(NAMESPACE_VARIABLE, "default"),
                    "graph": graph,
                    "action": action,
                    **options,
                    **({"params": trigger_parameters(params)} if params else {}),
                }
            )
        except (NumericParameterError, ParameterSyntaxError) as error:
            invalid_argument(error.message, as_json, details=error.details)
        except ValidationError as error:
            invalid = {
                issue["loc"][0]
                for issue in error.errors(include_input=False, include_context=False)
                if issue["loc"]
            }
            if "timezone" in invalid:
                _invalid_timezone(as_json)
            for name, expected in (
                ("cron", "valid five-field cron expression or macro"),
                ("misfire", "skip or fire_once"),
                ("misfire_grace_seconds", "60 to 86400 seconds"),
                ("graph_version", "gv_... version ID"),
            ):
                if name in invalid:
                    flag = name.removesuffix("_seconds").replace("_", "-")
                    invalid_argument(
                        f"invalid --{flag} (expected {expected})",
                        as_json,
                        details={
                            "field_path": name,
                            "rule": f"invalid_{name}",
                            "expected": expected,
                        },
                    )
            invalid_argument("invalid schedule arguments", as_json)
        except (ValueError, RecursionError):
            invalid_argument("invalid --param (expected KEY=JSON)", as_json)
        if command.timezone is not None:
            try:
                ZoneInfo(command.timezone)
            except (ZoneInfoNotFoundError, OSError, ValueError):
                _invalid_timezone(as_json)
        read_namespace(environment, namespace)
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        async with settings.client(diagnostics) as client:
            return await client.schedule(command)

    report(
        diagnostics,
        FINISHED,
        call,
        as_json,
        lambda result: summary(result, action),
        response_document,
    )
