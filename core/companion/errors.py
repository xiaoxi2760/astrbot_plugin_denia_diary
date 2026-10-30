"""陪伴内核的错误类型。

``CompanionError`` 的对外出口在 ``adapters/companion/errors.py``（契约要求），
那里只是 re-export 本定义；core 自身不能 import adapters，所以真身放在这里。
"""

from __future__ import annotations

# 错误码只用契约里冻结的六个，B 据此映射 HTTP 状态：
#   invalid_request→400 / not_found→404 / forbidden→403
#   conflict→409 / unavailable→503 / uncertain→409
ERROR_CODES = (
    "invalid_request",
    "not_found",
    "forbidden",
    "conflict",
    "unavailable",
    "uncertain",
)


class CompanionError(Exception):
    """陪伴内核统一业务错误。

    ``code`` 必须是 :data:`ERROR_CODES` 之一；``message`` 面向调用方展示，
    **不得**夹带凭据、内部路径或工具原始输出等私密内容。
    """

    def __init__(self, code: str, message: str) -> None:
        if code not in ERROR_CODES:
            raise ValueError(f"unknown companion error code: {code!r}")
        super().__init__(message)
        self.code = code
        self.message = message

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"CompanionError({self.code!r}, {self.message!r})"


def invalid_request(message: str) -> CompanionError:
    return CompanionError("invalid_request", message)


def not_found(message: str) -> CompanionError:
    return CompanionError("not_found", message)


def forbidden(message: str) -> CompanionError:
    return CompanionError("forbidden", message)


def conflict(message: str) -> CompanionError:
    return CompanionError("conflict", message)


def unavailable(message: str) -> CompanionError:
    return CompanionError("unavailable", message)


def uncertain(message: str) -> CompanionError:
    return CompanionError("uncertain", message)
