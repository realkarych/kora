from typing import NoReturn


def clear_traceback(error: BaseException) -> None:
    error.__traceback__ = None


def clear_exception_details(error: BaseException) -> None:
    clear_traceback(error)
    error.__cause__ = None
    error.__context__ = None


def raise_safe(error: BaseException) -> NoReturn:
    try:
        raise error
    finally:
        error.__cause__ = None
        error.__context__ = None
        del error
