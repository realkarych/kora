from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from pathlib import Path

from kora.client.documents import NAMESPACE
from kora.client.errors import ClientError, Failure
from kora.client.personal import (
    STATE_VARIABLE,
    PersonalRuntime,
    UnsafeState,
    check_connection,
    personal_directory,
    read_personal_profile,
)
from kora.client.transport import TOKEN, KoraClient, direct_origin
from kora.observability import ProcessDiagnostics

URL_VARIABLE = "KORA_URL"
URL_OPTION = "--url"
CA_BUNDLE_VARIABLE = "KORA_CA_BUNDLE"
CLI_CREDENTIAL_VARIABLE = "KORA_TOKEN"
MCP_CREDENTIAL_VARIABLE = "KORA_MCP_TOKEN"
NAMESPACE_VARIABLE = "KORA_NAMESPACE"
NAMESPACE_OPTION = "--namespace"


class ConfigurationProblem(StrEnum):
    MISSING = "missing"
    INVALID = "invalid"
    PERMISSIONS = "permissions"


class ClientConfigurationError(ValueError):
    def __init__(self, variable: str, problem: ConfigurationProblem) -> None:
        super().__init__(f"{variable}: {problem.value}")
        self.variable = variable
        self.problem = problem


@dataclass(frozen=True, slots=True)
class ClientSettings:
    url: str
    token: str
    ca_bundle: Path | None = None
    state_dir: Path | None = None
    service: PersonalRuntime | None = None

    def __repr__(self) -> str:
        return f"ClientSettings(url={self.url!r})"

    def client(self, diagnostics: ProcessDiagnostics) -> KoraClient:
        try:
            return KoraClient(
                self.url,
                self.token,
                ca_bundle=self.ca_bundle,
                diagnostics=diagnostics,
                _check_connection=partial(
                    check_connection, self.state_dir, self.service
                )
                if self.service is not None and self.state_dir is not None
                else None,
            )
        except ClientError as error:
            if self.ca_bundle is None or error.reason is not Failure.TLS:
                raise
            raise ClientConfigurationError(
                CA_BUNDLE_VARIABLE, ConfigurationProblem.INVALID
            ) from None


def _personal(environment: Mapping[str, str]) -> bool:
    return (
        URL_VARIABLE not in environment and CLI_CREDENTIAL_VARIABLE not in environment
    )


def read_client_settings(
    environment: Mapping[str, str],
    credential_variable: str,
    url: str | None = None,
    *,
    personal_default: bool = False,
) -> ClientSettings:
    if (
        url is None
        and credential_variable == CLI_CREDENTIAL_VARIABLE
        and _personal(environment)
        and (personal_default or STATE_VARIABLE in environment)
    ):
        try:
            directory = personal_directory(environment)
            service, token = read_personal_profile(directory)
        except (UnsafeState, PermissionError):
            raise ClientConfigurationError(
                STATE_VARIABLE, ConfigurationProblem.PERMISSIONS
            ) from None
        except (ValueError, OSError):
            raise ClientConfigurationError(
                STATE_VARIABLE, ConfigurationProblem.INVALID
            ) from None
        return ClientSettings(service.url, token, state_dir=directory, service=service)
    source = URL_VARIABLE if url is None else URL_OPTION
    origin = environment.get(URL_VARIABLE, "") if url is None else url
    if not origin:
        raise ClientConfigurationError(source, ConfigurationProblem.MISSING)
    try:
        direct_origin(origin)
    except ClientError:
        raise ClientConfigurationError(source, ConfigurationProblem.INVALID) from None
    token = environment.get(credential_variable, "")
    if not token:
        raise ClientConfigurationError(
            credential_variable, ConfigurationProblem.MISSING
        )
    if not TOKEN.fullmatch(token):
        raise ClientConfigurationError(
            credential_variable, ConfigurationProblem.INVALID
        )
    bundle = environment.get(CA_BUNDLE_VARIABLE)
    if bundle == "":
        raise ClientConfigurationError(CA_BUNDLE_VARIABLE, ConfigurationProblem.INVALID)
    return ClientSettings(origin, token, None if bundle is None else Path(bundle))


def read_namespace(environment: Mapping[str, str], option: str | None) -> str:
    source = NAMESPACE_VARIABLE if option is None else NAMESPACE_OPTION
    fallback = (
        "default" if STATE_VARIABLE in environment and _personal(environment) else ""
    )
    value = environment.get(NAMESPACE_VARIABLE, fallback) if option is None else option
    if not value:
        raise ClientConfigurationError(source, ConfigurationProblem.MISSING)
    if NAMESPACE.fullmatch(value) is None:
        raise ClientConfigurationError(source, ConfigurationProblem.INVALID)
    return value
