# SPDX-License-Identifier: MPL-2.0

class CyberBrainError(Exception):
    """Base CyberBrain error."""


class ConfigurationError(CyberBrainError):
    """Invalid or missing runtime configuration."""


class RateLimitedError(CyberBrainError):
    """Work rejected because a runtime budget is exhausted.

    Distinct from ``ConfigurationError`` on purpose: the configuration is
    correct and the same request may succeed after the quota window resets.
    """

    def __init__(self, message: str = "runtime quota exceeded", *, retry_after: int | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class EmbeddingError(CyberBrainError):
    """Embedding generation failed or returned an incompatible vector."""


class StorageError(CyberBrainError):
    """Storage operation failed."""


class ConflictError(CyberBrainError):
    """Entity evolution conflict or concurrent mutation."""


class SensitiveDataError(CyberBrainError):
    """Ingestion rejected because content appears to contain sensitive credentials."""


class ProviderUnavailableError(CyberBrainError):
    """External reasoning/provider transport is unavailable or timed out."""


class ProviderResponseError(CyberBrainError):
    """External provider returned an invalid or explicit error response."""

    def __init__(self, message: str, *, error_type: str | None = None) -> None:
        super().__init__(message)
        self.error_type = error_type
