"""API-specific adapter for posts endpoints."""

from __future__ import annotations

from typing import Any, Optional

from requests import Response

from api.clients.base_client import BaseAPIClient, JsonType


class PostsClient(BaseAPIClient):
    """
    Adapter over :class:`BaseAPIClient` for posts resources.

    Domain methods call the shared verb interface so retry, pooling, and
    circuit-breaker behaviour apply without changing the base fixture.
    """

    def list_posts(self, params: Optional[Any] = None, **kwargs: Any) -> Response:
        """List posts (``GET /posts``)."""
        return self.get("/posts", params=params, **kwargs)

    def get_post(self, post_id: int, **kwargs: Any) -> Response:
        """Fetch a single post by id (``GET /posts/{id}``)."""
        return self.get(f"/posts/{post_id}", **kwargs)

    def create_post(self, payload: JsonType, **kwargs: Any) -> Response:
        """Create a post (``POST /posts``)."""
        return self.post("/posts", json=payload, **kwargs)

    def update_post(self, post_id: int, payload: JsonType, **kwargs: Any) -> Response:
        """Replace a post (``PUT /posts/{id}``)."""
        return self.put(f"/posts/{post_id}", json=payload, **kwargs)

    def delete_post(self, post_id: int, **kwargs: Any) -> Response:
        """Delete a post (``DELETE /posts/{id}``)."""
        return self.delete(f"/posts/{post_id}", **kwargs)
