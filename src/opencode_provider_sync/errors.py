"""Exception hierarchy for opencode-provider-sync."""

from __future__ import annotations


class ToolError(Exception):
    """Base class for expected, user-facing errors."""


class SettingsError(ToolError):
    """Invalid or unreadable tool settings file."""


class ConfigError(ToolError):
    """OpenCode configuration problem."""


class JsoncError(ConfigError):
    """JSONC syntax error."""


class ConfigConflictError(ConfigError):
    """Configuration contains a value we must not overwrite."""


class DiscoveryError(ToolError):
    """Unable to determine which configuration file to use."""


class ApiError(ToolError):
    """OpenRouter API returned an error or invalid data."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class NetworkError(ApiError):
    """Network/transport failure while talking to OpenRouter."""


class IncompleteResponseError(ApiError):
    """API response is malformed or incomplete; never treat as 'no providers'."""


class EmptyEndpointsError(IncompleteResponseError):
    """OpenRouter returned an empty endpoints list (e.g. router/batch models).

    Existing variants must be kept; this is never treated as provider removal.
    """


class ModelNotFoundError(ApiError):
    """OpenRouter reports that the model does not exist (HTTP 404)."""


class CacheError(ToolError):
    """Cache failure (non-fatal in most cases)."""


class OfflineCacheMiss(CacheError):
    """Offline mode requested but no cached response exists."""


class StaleCacheError(CacheError):
    """Only stale cache is available and its use was not allowed."""


class StateError(ToolError):
    """Ownership state file problem."""


class LockError(ToolError):
    """Another instance holds the update lock."""


class BackupError(ToolError):
    """Backup or restore failure."""


class TransactionError(ToolError):
    """Atomic config update failure."""


class TransactionConflictError(TransactionError):
    """Configuration was modified by another process during the update."""


class OperationCancelled(ToolError):
    """A cancellable background operation was cancelled before completion."""


class PlanChanged(TransactionConflictError):
    """Inputs used to prepare an update plan changed before it could be applied."""


class SchedulerError(ToolError):
    """Scheduled task management failure."""
