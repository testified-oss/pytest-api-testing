"""Deep BaseAPIClient: retries, circuit breaker, and connection pooling."""

from __future__ import annotations

import threading
import time
from typing import Any, Iterable, Mapping, MutableMapping, Optional, Sequence, Tuple, Union

import requests
from requests import Response
from requests.adapters import DEFAULT_POOLSIZE, HTTPAdapter
from requests.auth import AuthBase
from urllib3.util.retry import Retry

AuthType = Optional[Union[Tuple[str, str], AuthBase]]
HeadersType = Optional[MutableMapping[str, str]]
ParamsType = Optional[Union[Mapping[str, Any], Sequence[Tuple[str, Any]]]]
DataType = Optional[Union[Mapping[str, Any], bytes, str]]
JsonType = Optional[Any]

DEFAULT_RETRY_STATUSES: Tuple[int, ...] = (429, 500, 502, 503, 504)
DEFAULT_RETRY_METHODS: Tuple[str, ...] = (
    "GET",
    "HEAD",
    "PUT",
    "DELETE",
    "OPTIONS",
    "TRACE",
)
# Statuses that trip/keep the breaker open when returned after retries settle.
BREAKER_FAILURE_STATUSES: frozenset[int] = frozenset({408, 429})


class CircuitOpenError(RuntimeError):
    """Raised when the circuit breaker is open and requests are blocked."""

    def __init__(self, message: str = "Circuit breaker is open; request blocked") -> None:
        super().__init__(message)


class CircuitBreaker:
    """
    Simple in-process circuit breaker (closed → open → half-open).

    State is process-local and is not shared across pytest-xdist workers.
    Mutations are serialized with a lock; half-open allows a single probe.
    """

    STATE_CLOSED = "closed"
    STATE_OPEN = "open"
    STATE_HALF_OPEN = "half_open"

    def __init__(
        self,
        *,
        enabled: bool = False,
        failure_threshold: int = 5,
        recovery_timeout: float = 30.0,
    ) -> None:
        self.enabled = enabled
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self.failure_count = 0
        self.state = self.STATE_CLOSED
        self._opened_at: Optional[float] = None
        self._lock = threading.Lock()

    def before_request(self) -> None:
        if not self.enabled:
            return

        with self._lock:
            if self.state == self.STATE_CLOSED:
                return

            if self.state == self.STATE_HALF_OPEN:
                raise CircuitOpenError(
                    "Circuit breaker is half-open; probe already in flight"
                )

            # STATE_OPEN
            if self._opened_at is None:
                raise CircuitOpenError()
            elapsed = time.monotonic() - self._opened_at
            if elapsed < self.recovery_timeout:
                raise CircuitOpenError(
                    f"Circuit breaker is open; retry after "
                    f"{self.recovery_timeout - elapsed:.1f}s"
                )
            # This caller becomes the single half-open probe.
            self.state = self.STATE_HALF_OPEN

    def record_success(self) -> None:
        if not self.enabled:
            return
        with self._lock:
            self.failure_count = 0
            self.state = self.STATE_CLOSED
            self._opened_at = None

    def record_failure(self) -> None:
        if not self.enabled:
            return
        with self._lock:
            self.failure_count += 1
            if (
                self.state == self.STATE_HALF_OPEN
                or self.failure_count >= self.failure_threshold
            ):
                self.state = self.STATE_OPEN
                self._opened_at = time.monotonic()


class BaseAPIClient:
    """
    Base API client for making HTTP requests.

    Deepens a thin Session wrapper with optional retry (exponential backoff),
    connection pooling, and an in-process circuit breaker. Public verb methods
    keep the same signatures for backward compatibility; ``self.session``
    remains public so fixtures can set headers.

    Note:
        The circuit breaker observes the **post-retry** outcome of
        ``session.request``. Intermediate failures consumed by urllib3 retries
        are not counted individually; prefer enabling retry *or* the breaker
        when precise failure counting matters.
    """

    def __init__(
        self,
        base_url: str,
        timeout: float = 10,
        auth: AuthType = None,
        *,
        max_retries: int = 0,
        backoff_factor: float = 0.5,
        retry_statuses: Iterable[int] = DEFAULT_RETRY_STATUSES,
        retry_methods: Iterable[str] = DEFAULT_RETRY_METHODS,
        pool_connections: int = DEFAULT_POOLSIZE,
        pool_maxsize: int = DEFAULT_POOLSIZE,
        circuit_breaker_enabled: bool = False,
        failure_threshold: int = 5,
        recovery_timeout: float = 30.0,
    ) -> None:
        """
        Initialize the API client.

        Args:
            base_url: The base URL for the API.
            timeout: Request timeout in seconds.
            auth: Basic auth tuple ``(username, password)`` or requests auth.
            max_retries: Total urllib3 retries (0 = disabled; default).
            backoff_factor: Exponential backoff factor for retries.
            retry_statuses: HTTP statuses that trigger a retry.
            retry_methods: HTTP methods allowed to retry (POST opt-in).
            pool_connections: Number of urllib3 connection pools to cache.
            pool_maxsize: Max connections to save per pool.
            circuit_breaker_enabled: Enable the in-process circuit breaker.
            failure_threshold: Failures before the breaker opens.
            recovery_timeout: Seconds to wait before half-open probe.
        """
        self.base_url = base_url
        self.timeout = timeout
        self.auth = auth
        self.max_retries = max_retries
        self.backoff_factor = backoff_factor
        self.retry_statuses = tuple(retry_statuses)
        self.retry_methods = tuple(method.upper() for method in retry_methods)
        self.pool_connections = pool_connections
        self.pool_maxsize = pool_maxsize

        self.session = requests.Session()
        if auth:
            self.session.auth = auth

        self._circuit_breaker = CircuitBreaker(
            enabled=circuit_breaker_enabled,
            failure_threshold=failure_threshold,
            recovery_timeout=recovery_timeout,
        )
        self._mount_adapters()

    def _build_retry(self) -> Retry:
        if self.max_retries <= 0:
            return Retry(total=0, read=False)

        return Retry(
            total=self.max_retries,
            backoff_factor=self.backoff_factor,
            status_forcelist=self.retry_statuses,
            allowed_methods=frozenset(self.retry_methods),
            raise_on_status=False,
            # Avoid long test-thread stalls on Retry-After (esp. 429).
            respect_retry_after_header=False,
        )

    def _mount_adapters(self) -> None:
        adapter = HTTPAdapter(
            max_retries=self._build_retry(),
            pool_connections=self.pool_connections,
            pool_maxsize=self.pool_maxsize,
        )
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)

    @staticmethod
    def _is_breaker_failure_status(status_code: int) -> bool:
        return status_code >= 500 or status_code in BREAKER_FAILURE_STATUSES

    def _request(
        self,
        method: str,
        endpoint: str,
        *,
        params: ParamsType = None,
        data: DataType = None,
        json: JsonType = None,
        headers: HeadersType = None,
        **kwargs: Any,
    ) -> Response:
        """
        Send an HTTP request through retry, pooling, and circuit breaker.

        Breaker accounting uses the final response (or raised
        ``RequestException``) after urllib3 retries have finished.
        """
        kwargs.setdefault("timeout", self.timeout)
        url = f"{self.base_url}{endpoint}"

        self._circuit_breaker.before_request()
        try:
            response = self.session.request(
                method=method.upper(),
                url=url,
                params=params,
                data=data,
                json=json,
                headers=headers,
                **kwargs,
            )
        except requests.RequestException:
            self._circuit_breaker.record_failure()
            raise

        if self._is_breaker_failure_status(response.status_code):
            self._circuit_breaker.record_failure()
        else:
            self._circuit_breaker.record_success()

        return response

    def get(
        self,
        endpoint: str,
        params: ParamsType = None,
        **kwargs: Any,
    ) -> Response:
        """Make a GET request to the API."""
        return self._request("GET", endpoint, params=params, **kwargs)

    def post(
        self,
        endpoint: str,
        data: DataType = None,
        json: JsonType = None,
        **kwargs: Any,
    ) -> Response:
        """Make a POST request to the API."""
        return self._request("POST", endpoint, data=data, json=json, **kwargs)

    def put(
        self,
        endpoint: str,
        data: DataType = None,
        json: JsonType = None,
        **kwargs: Any,
    ) -> Response:
        """Make a PUT request to the API."""
        return self._request("PUT", endpoint, data=data, json=json, **kwargs)

    def delete(self, endpoint: str, **kwargs: Any) -> Response:
        """Make a DELETE request to the API."""
        return self._request("DELETE", endpoint, **kwargs)

    def patch(
        self,
        endpoint: str,
        data: DataType = None,
        json: JsonType = None,
        **kwargs: Any,
    ) -> Response:
        """Make a PATCH request to the API."""
        return self._request("PATCH", endpoint, data=data, json=json, **kwargs)

    def close(self) -> None:
        """Close the session."""
        self.session.close()
