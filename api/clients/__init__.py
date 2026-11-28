"""API client adapters."""

from api.clients.base_client import (
    BaseAPIClient,
    CircuitBreaker,
    CircuitOpenError,
    DEFAULT_RETRY_METHODS,
    DEFAULT_RETRY_STATUSES,
)
from api.clients.posts_client import PostsClient

__all__ = [
    "BaseAPIClient",
    "CircuitBreaker",
    "CircuitOpenError",
    "DEFAULT_RETRY_METHODS",
    "DEFAULT_RETRY_STATUSES",
    "PostsClient",
]
