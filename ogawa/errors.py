"""Shared exception types for ogawa."""


class OgawaError(Exception):
    """Base class for expected application errors."""


class ConfigError(OgawaError):
    """Configuration is missing, malformed, or invalid."""


class ValidationError(OgawaError):
    """Input failed validation."""


class NotFoundError(OgawaError):
    """Requested resource does not exist."""


class ConflictError(OgawaError):
    """An idempotency key was reused with a different payload."""


class StorageError(OgawaError):
    """The storage layer failed in a way that is safe to report generically."""
