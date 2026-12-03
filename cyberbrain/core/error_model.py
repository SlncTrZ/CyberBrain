# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from cyberbrain.core.errors import (
    ConfigurationError,
    ConflictError,
    EmbeddingError,
    ProviderResponseError,
    ProviderUnavailableError,
    RateLimitedError,
    SensitiveDataError,
    StorageError,
)


class ErrorType(StrEnum):
    AUTHENTICATION = "authentication_error"
    VALIDATION = "validation_error"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"
    SENSITIVE_DATA = "sensitive_data"
    CONFIGURATION = "configuration_error"
    RATE_LIMITED = "rate_limited"
    UNAVAILABLE = "unavailable"
    INTERNAL = "internal_error"


@dataclass(frozen=True)
class ErrorEnvelope:
    type: ErrorType
    message: str
    retryable: bool

    def as_dict(self) -> dict:
        return {
            "error": {
                "type": self.type.value,
                "message": self.message,
                "retryable": self.retryable,
            }
        }


def classify_error(exc: Exception) -> ErrorEnvelope:
    if isinstance(exc, SensitiveDataError):
        return ErrorEnvelope(ErrorType.SENSITIVE_DATA, str(exc), False)
    if isinstance(exc, ConflictError):
        return ErrorEnvelope(ErrorType.CONFLICT, str(exc), False)
    if isinstance(exc, RateLimitedError):
        # Quota exhaustion is transient: the same request can succeed in a
        # later window, so clients must back off instead of reconfiguring.
        return ErrorEnvelope(ErrorType.RATE_LIMITED, str(exc), True)
    if isinstance(exc, ConfigurationError):
        return ErrorEnvelope(ErrorType.CONFIGURATION, str(exc), False)
    if isinstance(exc, EmbeddingError | StorageError | ProviderUnavailableError):
        # Generic message: storage/embedding failures can carry backend
        # details (paths, DSNs, driver errors). The detail stays in the
        # server log (see _error_text in mcp/server.py), never in the client
        # envelope.
        return ErrorEnvelope(ErrorType.UNAVAILABLE, "service temporarily unavailable", True)
    if isinstance(exc, ProviderResponseError):
        return ErrorEnvelope(ErrorType.INTERNAL, "provider response error", False)
    if isinstance(exc, ValueError | TypeError | KeyError):
        return ErrorEnvelope(ErrorType.VALIDATION, str(exc), False)
    return ErrorEnvelope(ErrorType.INTERNAL, "internal CyberBrain error", False)


def not_found(message: str) -> ErrorEnvelope:
    return ErrorEnvelope(ErrorType.NOT_FOUND, message, False)
