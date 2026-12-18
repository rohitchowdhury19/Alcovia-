"""Shared error definitions for the Alcovia tool layer."""

VALID_ERROR_CODES = frozenset(
    {"forbidden", "not_found", "invalid_request", "needs_clarification"}
)


class ToolError(Exception):
    """Structured tool error serialized into the standard `{ok: false, error: ...}` response."""

    def __init__(self, code: str, message: str) -> None:
        if code not in VALID_ERROR_CODES:
            raise ValueError(f"Unsupported tool error code: {code}")
        super().__init__(message)
        self.code = code
        self.message = message

    def to_dict(self) -> dict:
        return {"ok": False, "error": {"code": self.code, "message": self.message}}
