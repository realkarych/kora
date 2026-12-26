from traceback import format_exception, walk_tb

from kora.engine.parameter_schema_references import ParameterReferenceRejected
from kora.engine.parameter_schema_scalars import ParameterScalarRejected
from kora.engine.parameter_schema_source import ParameterSchemaSourceRejected


def assert_private_source_released(
    error: ParameterReferenceRejected
    | ParameterScalarRejected
    | ParameterSchemaSourceRejected,
    private: str,
) -> None:
    assert error.__cause__ is error.__context__ is None
    assert private not in "".join(format_exception(error))
    for frame, _ in walk_tb(error.__traceback__):
        module: object = frame.f_globals.get("__name__")
        if isinstance(module, str) and module.startswith("kora."):
            assert all(value is error.reason for value in frame.f_locals.values())
