"""Deep BaseAPIClient: retries, circuit breaker, and connection pooling."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from typing import Any, Iterable, Iterator, Mapping, MutableMapping, Optional, Sequence, Tuple, Union

import requests
from requests import Response
from requests.adapters import DEFAULT_POOLSIZE, HTTPAdapter
from requests.auth import AuthBase
from urllib3.util.retry import Retry

try:  # POSIX advisory file locks (used by FileBreakerStore).
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

try:  # Windows byte-range file locks (used by FileBreakerStore).
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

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


@dataclass
class BreakerSnapshot:
    """Circuit breaker state. Mutated in place inside a store transaction."""

    state: str = "closed"
    failure_count: int = 0
    # Store clock reading (see ``BreakerStore.now``) when the breaker opened.
    opened_at: Optional[float] = None
    # Store clock reading when the current half-open probe started.
    probe_started_at: Optional[float] = None


class BreakerStore:
    """Where circuit breaker state lives. Subclasses decide the sharing scope."""

    def now(self) -> float:
        """Clock used for ``opened_at`` / ``probe_started_at``."""
        raise NotImplementedError

    def transaction(self) -> Iterator[BreakerSnapshot]:
        """
        Yield exclusive access to the snapshot.

        Changes are persisted only when the block exits normally. If the block
        raises, the mutation is not persisted.
        """
        raise NotImplementedError

    def read(self) -> BreakerSnapshot:
        """Return a copy of the current snapshot."""
        with self.transaction() as snapshot:
            return replace(snapshot)


class InMemoryBreakerStore(BreakerStore):
    """Process-local store. Default when not running under pytest-xdist."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._snapshot = BreakerSnapshot()

    def now(self) -> float:
        return time.monotonic()

    @contextmanager
    def transaction(self) -> Iterator[BreakerSnapshot]:
        with self._lock:
            yield self._snapshot


class FileBreakerStore(BreakerStore):
    """
    Breaker state in a JSON file shared by every process that uses ``path``.

    Each transaction takes an exclusive lock on ``<path>.lock``, loads the
    snapshot, lets the caller mutate it, and writes it back atomically
    (temp file + ``os.replace``) only if it changed. Wall-clock time is used
    because ``time.monotonic()`` is not comparable across processes.
    """

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock_path = f"{path}.lock"
        self._thread_lock = threading.Lock()

    def now(self) -> float:
        return time.time()

    @contextmanager
    def transaction(self) -> Iterator[BreakerSnapshot]:
        with self._thread_lock, open(self._lock_path, "a+b") as lock_fh:
            _acquire_file_lock(lock_fh)
            try:
                snapshot = self._load()
                before = asdict(snapshot)
                yield snapshot
                if asdict(snapshot) != before:
                    self._save(snapshot)
            finally:
                _release_file_lock(lock_fh)

    def _load(self) -> BreakerSnapshot:
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                return BreakerSnapshot(**json.load(fh))
        except (OSError, ValueError, TypeError):
            # Missing or unreadable state means a fresh, closed breaker.
            return BreakerSnapshot()

    def _save(self, snapshot: BreakerSnapshot) -> None:
        tmp_path = f"{self.path}.{os.getpid()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(asdict(snapshot), fh)
        os.replace(tmp_path, self.path)


def _acquire_file_lock(fh: Any) -> None:
    if fcntl is not None:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        return
    # Windows: LK_LOCK gives up after ~10s, so retry until acquired.
    fh.seek(0)
    while True:
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            return
        except OSError:
            time.sleep(0.01)


def _release_file_lock(fh: Any) -> None:
    if fcntl is not None:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return
    fh.seek(0)
    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


def _select_breaker_store(base_url: str, shared: Optional[bool]) -> BreakerStore:
    """
    Choose where breaker state lives.

    ``shared=None`` (default) uses a file-backed store only inside a
    pytest-xdist worker (``PYTEST_XDIST_WORKER`` is set), so the failure
    threshold and the half-open probe are global across workers. Shared
    state is keyed by ``PYTEST_XDIST_TESTRUNUID`` and ``base_url``, so
    separate test runs do not inherit each other's state.

    Outside xdist, ``shared=True`` still uses a file, keyed only by
    ``base_url``; that state persists across runs until the file is removed.
    """
    if shared is None:
        shared = "PYTEST_XDIST_WORKER" in os.environ
    if not shared:
        return InMemoryBreakerStore()

    run_id = os.environ.get("PYTEST_XDIST_TESTRUNUID", "standalone")
    url_key = hashlib.sha256(base_url.encode("utf-8")).hexdigest()[:16]
    path = os.path.join(tempfile.gettempdir(), f"api_breaker_{run_id}_{url_key}.json")
    return FileBreakerStore(path)


class CircuitBreaker:
    """
    Simple circuit breaker (closed → open → half-open).

    State lives in a ``BreakerStore``. By default that store is in-process;
    under pytest-xdist, ``BaseAPIClient`` uses a file shared by all workers.
    Each transition runs in one store transaction, so the failure threshold
    is global and only one caller probes while half-open.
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
        store: Optional[BreakerStore] = None,
    ) -> None:
        self.enabled = enabled
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self._store = store if store is not None else InMemoryBreakerStore()

    @property
    def state(self) -> str:
        return self._store.read().state

    @property
    def failure_count(self) -> int:
        return self._store.read().failure_count

    def before_request(self) -> None:
        if not self.enabled:
            return

        with self._store.transaction() as snap:
            now = self._store.now()
            if snap.state == self.STATE_CLOSED:
                return

            if snap.state == self.STATE_OPEN:
                if snap.opened_at is None:
                    raise CircuitOpenError()
                elapsed = now - snap.opened_at
                if elapsed < self.recovery_timeout:
                    raise CircuitOpenError(
                        f"Circuit breaker is open; retry after "
                        f"{self.recovery_timeout - elapsed:.1f}s"
                    )
            else:  # STATE_HALF_OPEN
                # A probe that never reported back (e.g. a crashed worker)
                # stops blocking new probes after one recovery_timeout.
                started = snap.probe_started_at
                if started is not None and now - started < self.recovery_timeout:
                    raise CircuitOpenError(
                        "Circuit breaker is half-open; probe already in flight"
                    )

            # This caller becomes the single half-open probe.
            snap.state = self.STATE_HALF_OPEN
            snap.probe_started_at = now

    def record_success(self) -> None:
        if not self.enabled:
            return
        with self._store.transaction() as snap:
            snap.failure_count = 0
            snap.state = self.STATE_CLOSED
            snap.opened_at = None
            snap.probe_started_at = None

    def record_failure(self) -> None:
        if not self.enabled:
            return
        with self._store.transaction() as snap:
            snap.failure_count += 1
            if (
                snap.state == self.STATE_HALF_OPEN
                or snap.failure_count >= self.failure_threshold
            ):
                snap.state = self.STATE_OPEN
                snap.opened_at = self._store.now()
                snap.probe_started_at = None


class BaseAPIClient:
    """
    Base API client for making HTTP requests.

    Deepens a thin Session wrapper with optional retry (exponential backoff),
    connection pooling, and a circuit breaker. The breaker is process-local
    by default and shared across pytest-xdist workers when running under
    xdist. Public verb methods keep the same signatures for backward
    compatibility; ``self.session`` remains public so fixtures can set headers.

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
        circuit_breaker_shared: Optional[bool] = None,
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
            circuit_breaker_enabled: Enable the circuit breaker.
            failure_threshold: Failures before the breaker opens.
            recovery_timeout: Seconds to wait before half-open probe.
            circuit_breaker_shared: Share breaker state through a file.
                ``None`` (default) enables this only inside a pytest-xdist
                worker; ``True`` / ``False`` force it on or off.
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
            store=_select_breaker_store(base_url, circuit_breaker_shared),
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
