"""Exceptions for the Cathedral Computer Use SDK."""

from __future__ import annotations

from typing import Any


class CathedralError(Exception):
    """Base error for cathedral-computer."""


class DesktopAuthError(CathedralError):
    """Raised when credentials are missing, unreadable, or rejected (401/403)."""


class DesktopAPIError(CathedralError):
    """Raised on an unexpected HTTP error from the Cathedral API."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        detail: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> None:
        super().__init__(f"HTTP {status_code} ({code}): {message}")
        self.status_code = status_code
        self.code = code
        self.message = message
        self.detail = detail or {}
        self.idempotency_key = idempotency_key


class DesktopSoldOutError(DesktopAPIError):
    """Raised when the sealed desktop pool is sold out (nothing charged)."""


class DesktopControlDisabledError(DesktopAPIError):
    """Raised when native /desktop/* endpoints are switched off (503 desktop_control_not_enabled)."""


class DesktopNotReadyError(DesktopAPIError):
    """Raised when the sandbox desktop display has not started yet."""


class DesktopInputUncertainError(DesktopAPIError):
    """Raised when input execution failed after actions may already have been sent.

    Callers should capture a fresh screenshot before deciding whether to retry.
    """

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        actions_executed: int = 0,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(status_code, code, message, detail=detail)
        self.actions_executed = actions_executed
        self.input_sent = True
