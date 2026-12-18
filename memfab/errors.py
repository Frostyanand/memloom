"""API error type (plan 19.1)."""
from __future__ import annotations


class ApiError(Exception):
    def __init__(self, code: str, message: str = "", status: int = 400, details: dict | None = None):
        super().__init__(message or code)
        self.code, self.message, self.status, self.details = code, message or code, status, details or {}

    def body(self) -> dict:
        return {"error": {"code": self.code, "message": self.message, "details": self.details}}


def invalid(msg: str, **d) -> ApiError:
    return ApiError("invalid_request", msg, 400, d)


def not_found(what: str, **d) -> ApiError:
    return ApiError("not_found", f"{what} not found", 404, d)


def conflict(msg: str, **d) -> ApiError:
    return ApiError("conflict", msg, 409, d)


def scope_denied(msg: str, **d) -> ApiError:
    return ApiError("scope_denied", msg, 403, d)


def unauthorized(msg: str = "missing or invalid token") -> ApiError:
    return ApiError("unauthorized", msg, 401)


def vault_locked() -> ApiError:
    return ApiError("vault_locked", "the buddy vault is locked or not initialised", 423)


def backpressure() -> ApiError:
    return ApiError("backpressure", "ingest queue is full, retry later", 429)
