from enum import StrEnum

from .json_types import JsonObject


class ErrorCode(StrEnum):
    INVALID_ARGUMENT = "invalid_argument"
    INVALID_CONFIG = "invalid_config"
    OUTSIDE_PROJECT = "outside_project"
    NOT_FOUND = "not_found"
    UNSUPPORTED_VERSION = "unsupported_version"
    UNSUPPORTED_LANGUAGE = "unsupported_language"
    UNAUTHORIZED = "unauthorized"
    DAEMON_UNAVAILABLE = "daemon_unavailable"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    GODOT_ERROR = "godot_error"
    PROCESS_ERROR = "process_error"
    UNSUPPORTED = "unsupported"


class GdmcpError(Exception):
    def __init__(self, code: ErrorCode, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint

    def to_dict(self) -> JsonObject:
        data: JsonObject = {"code": self.code.value, "message": self.message}
        if self.hint is not None:
            data["hint"] = self.hint
        return data
