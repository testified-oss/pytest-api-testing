"""API client adapters."""

from api.clients.base_client import (
    BREAKER_FAILURE_STATUSES,
    BaseAPIClient,
    BreakerStore,
    CircuitBreaker,
    CircuitOpenError,
    DEFAULT_RETRY_METHODS,
    DEFAULT_RETRY_STATUSES,
    FileBreakerStore,
    InMemoryBreakerStore,
)
from api.clients.posts_client import PostsClient

__all__ = [
    "BREAKER_FAILURE_STATUSES",
    "BaseAPIClient",
    "BreakerStore",
    "CircuitBreaker",
    "CircuitOpenError",
    "DEFAULT_RETRY_METHODS",
    "DEFAULT_RETRY_STATUSES",
    "FileBreakerStore",
    "InMemoryBreakerStore",
    "PostsClient",
]
