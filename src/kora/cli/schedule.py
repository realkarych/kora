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
        return "No weekly schedule." if action == "show" else "Weekly schedule updated."
    item = result.response.items[0]
    next_fire = (
        "paused"
        if item.next_fire_at is None
        else f"next {item.next_fire_at.isoformat()}"
    )
    text = f"{item.graph_version} {item.day} {item.time} {item.timezone}, {next_fire}"
    if item.last is not None:
        last = item.last
        text += (
            f"\nLast {last.at.isoformat()} {last.outcome} {last.run_id or last.reason}"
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
                for name, value in fields.items()
                if value is None
            ]
            if missing:
                invalid_argument(
                    f"schedule set requires {', '.join(missing)}", as_json=False
                )
        try:
            command = ScheduleCommand.model_validate(
                {
                    "namespace": namespace
                    if namespace is not None
                    else environment.get(NAMESPACE_VARIABLE, "default"),
                    "graph": graph,
                    "action": action,
                    **{k: v for k, v in fields.items() if v is not None},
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
                ("day", "mon through sun"),
                ("time", "24-hour HH:MM"),
                ("graph_version", "gv_... version ID"),
            ):
                if name in invalid:
                    flag = name.replace("_", "-")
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
        lambda result: result.document,
    )
