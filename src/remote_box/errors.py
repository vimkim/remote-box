"""Semantic errors and exit codes for remote-box."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

EXIT_SUCCESS = 0
EXIT_DOMAIN_FAILURE = 1
EXIT_INVALID_USAGE = 2
EXIT_RETRY_SAFE = 75
EXIT_CONFIG_ERROR = 78
EXIT_SIGINT = 130


@dataclass
class RboxError(Exception):
    """Structured error carrying machine code, fix guidance, and exit/HTTP codes."""

    code: str
    message: str
    fix: str = ""
    exit_code: int = EXIT_DOMAIN_FAILURE
    http_status: int = 400
    transient: bool = False
    details: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"

    def to_dict(self) -> dict[str, Any]:
        err: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "transient": self.transient,
        }
        if self.fix:
            err["fix"] = self.fix
        if self.details:
            err["details"] = self.details
        return err
