"""WireLog analytics client. Zero external dependencies — stdlib only."""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import queue
import threading
import time
import uuid
import warnings
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from wirelog.ratelimit import (
    DropReason,
    RateLimitConfig,
    RateLimiter,
    RateLimitStats,
    parse_retry_after,
)

__version__ = "0.3.0"

_BATCH_MAX = 10
_QUEUE_MAX = 10000
_MAX_BATCH_API_SIZE = 2000
_RETRY_MAX = 3
_RETRY_BASE_S = 1.0
_RETRY_MAX_DELAY_S = 30.0
_DEFAULT_FLUSH_INTERVAL = 2.0
_DEFAULT_TIMEOUT = 30
_DEFAULT_HOST = "https://api.wirelog.ai"
_BUCKET_COUNT = 100000
_MISSING = object()


class WireLogError(Exception):
    """Raised when the WireLog API returns an error.

    ``retry_after`` is set to the parsed Retry-After header value (seconds)
    on 429 responses, or 0.0 if absent or unparseable.
    """

    def __init__(self, status: int, message: str, retry_after: float = 0.0) -> None:
        super().__init__(f"WireLog API {status}: {message}")
        self.status = status
        self.retry_after = retry_after


class RateLimitedError(Exception):
    """Reported to ``on_error`` when an event is dropped by the per-instance rate limiter."""

    def __init__(self, reason: DropReason) -> None:
        super().__init__(f"wirelog: event dropped (rate limited: {reason.value})")
        self.reason = reason


class PayloadTooLargeError(Exception):
    """Reported to ``on_error`` when an event exceeds ``max_event_bytes``."""

    def __init__(self, size: int, limit: int) -> None:
        super().__init__(
            f"wirelog: event dropped (payload {size} bytes exceeds {limit})"
        )
        self.size = size
        self.limit = limit


class WireLog:
    """WireLog analytics client.

    Zero external dependencies. Uses only the Python standard library.

    By default, ``track()`` buffers events in memory and flushes them
    in batches via a background thread (non-blocking). Call ``close()``
    (or use as a context manager) to flush remaining events on shutdown.

    Set ``flush_interval=0`` to disable background batching and send
    each ``track()`` call synchronously (legacy behavior).

    Args:
        api_key: API key (pk_, sk_, or aat_). Falls back to WIRELOG_API_KEY env var.
        host: API base URL. Falls back to WIRELOG_HOST env var. Default https://api.wirelog.ai.
        timeout: HTTP timeout in seconds. Default 30.
        flush_interval: Seconds between automatic background flushes. Default 2.0.
            Set to 0 to disable background batching (every track() blocks).
        batch_size: Max events per batch request. Default 10.
        queue_size: Max events buffered in memory. Default 10000.
            When full, oldest events are dropped.
        on_error: Callback for background errors. Called from the flush thread.
            If None, background errors are silently discarded.
        disabled: If True, track() is a no-op. Useful for test environments.
    """

    def __init__(
        self,
        api_key: str | None = None,
        host: str | None = None,
        timeout: int = _DEFAULT_TIMEOUT,
        flush_interval: float = _DEFAULT_FLUSH_INTERVAL,
        batch_size: int = _BATCH_MAX,
        queue_size: int = _QUEUE_MAX,
        on_error: Callable[[Exception], None] | None = None,
        disabled: bool = False,
        rate_limit: RateLimitConfig | None = None,
        environment: str = "production",
        choice_seed: str | None = None,
        _now: Callable[[], float] | None = None,
    ) -> None:
        self.api_key = api_key or os.environ.get("WIRELOG_API_KEY", "")
        self.choice_seed = (
            choice_seed
            or os.environ.get("WIRELOG_CHOICE_SEED", "")
            or self.api_key
        )
        self.host = (
            host or os.environ.get("WIRELOG_HOST", _DEFAULT_HOST)
        ).rstrip("/")
        self.timeout = timeout
        self.disabled = disabled
        self.environment = environment or "production"
        self._on_error = on_error
        self._batch_size = min(max(batch_size, 1), 2000)
        self._flush_interval = flush_interval
        self._closed = False
        self._limiter = RateLimiter(rate_limit, now=_now)
        self._now = _now or time.time
        self._stats_lock = threading.RLock()
        self._user_id: str | None = None
        self._device_id: str | None = None
        self._choice_subject_unit: str | None = None
        self._choice_units: dict[str, str] = {}
        self._choice_unit_warnings: set[str] = set()
        self._sdk_stats: dict[str, int] = {
            "exposure_count": 0,
        }

        # Async mode: background thread + queue.
        self._async = flush_interval > 0
        if self._async and not disabled:
            self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(
                maxsize=queue_size
            )
            self._flush_event = threading.Event()
            self._thread = threading.Thread(
                target=self._worker, daemon=True, name="wirelog-flush"
            )
            self._thread.start()
            atexit.register(self.close)

    def __enter__(self) -> WireLog:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    # --- Public API ---

    def track(
        self,
        event_type: str,
        *,
        user_id: str | None = None,
        device_id: str | None = None,
        session_id: str | None = None,
        event_properties: dict[str, Any] | None = None,
        user_properties: dict[str, Any] | None = None,
        insert_id: str | None = None,
        origin: str | None = None,
        client_originated: bool | None = None,
    ) -> dict[str, Any] | None:
        """Track a single event.

        In async mode (default): enqueues the event and returns None.
        In sync mode (flush_interval=0): sends immediately, returns {"accepted": N}.
        """
        if self.disabled or self._closed:
            return None

        # L1+L2: rate limit BEFORE body construction so a hot loop is cheap.
        reason = self._limiter.allow()
        if reason is not DropReason.NONE:
            self._report_error(RateLimitedError(reason))
            return None

        body: dict[str, Any] = {"event_type": event_type}
        if user_id is not None:
            body["user_id"] = user_id
        if device_id is not None:
            body["device_id"] = device_id
        if session_id is not None:
            body["session_id"] = session_id
        if event_properties is not None:
            body["event_properties"] = event_properties
        if user_properties is not None:
            body["user_properties"] = user_properties
        body["insert_id"] = insert_id or uuid.uuid4().hex
        if origin is not None:
            body["origin"] = origin
        if client_originated is not None:
            body["clientOriginated"] = client_originated
        body["time"] = _iso_now()
        body["library"] = f"wirelog-python/{__version__}"

        # L5: per-event payload size cap.
        max_bytes = self._limiter.max_event_bytes()
        if max_bytes > 0:
            try:
                serialized = json.dumps(body).encode("utf-8")
            except (TypeError, ValueError) as exc:
                self._limiter.record_payload_drop()
                self._report_error(exc)
                return None
            if len(serialized) > max_bytes:
                self._limiter.record_payload_drop()
                self._report_error(PayloadTooLargeError(len(serialized), max_bytes))
                return None

        if not self._async:
            return self._post("/track", body)

        # Non-blocking enqueue.
        try:
            self._queue.put_nowait(body)
        except queue.Full:
            # Drop oldest event to make room.
            try:
                self._queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._queue.put_nowait(body)
            except queue.Full:
                self._report_error(
                    RuntimeError("wirelog: event dropped (queue full)")
                )
        return None

    def track_batch(
        self,
        events: list[dict[str, Any]],
        *,
        origin: str | None = None,
        client_originated: bool | None = None,
    ) -> dict[str, Any]:
        """Track multiple events in a single request (up to 2000).

        Always sends immediately, regardless of async/sync mode.

        Each event in the batch is checked individually against the
        per-instance rate limiter (L1+L2) and the per-event payload size
        cap (L5). Events that fail either check are silently dropped from
        the batch and counted in ``rate_limit_stats()``. Batches larger
        than 2000 events raise ``ValueError`` (matches the server's
        ``MaxBatchSize``). When the client is disabled or closed, returns
        ``{"accepted": 0}`` without sending.
        """
        if self.disabled or self._closed:
            return {"accepted": 0}
        if len(events) > _MAX_BATCH_API_SIZE:
            raise ValueError(
                f"wirelog: batch of {len(events)} events exceeds max {_MAX_BATCH_API_SIZE}"
            )

        survivors: list[dict[str, Any]] = []
        max_bytes = self._limiter.max_event_bytes()
        for event in events:
            reason = self._limiter.allow()
            if reason is not DropReason.NONE:
                self._report_error(RateLimitedError(reason))
                continue
            if max_bytes > 0:
                try:
                    serialized = json.dumps(event).encode("utf-8")
                except (TypeError, ValueError) as exc:
                    self._limiter.record_payload_drop()
                    self._report_error(exc)
                    continue
                if len(serialized) > max_bytes:
                    self._limiter.record_payload_drop()
                    self._report_error(
                        PayloadTooLargeError(len(serialized), max_bytes)
                    )
                    continue
            survivors.append(event)

        if not survivors:
            return {"accepted": 0}

        body: dict[str, Any] = {"events": survivors}
        if origin is not None:
            body["origin"] = origin
        if client_originated is not None:
            body["clientOriginated"] = client_originated
        return self._post("/track", body)

    def query(
        self,
        q: str,
        *,
        format: str = "llm",
        limit: int = 100,
        offset: int = 0,
    ) -> Any:
        """Run a pipe DSL query. Returns Markdown (default), JSON, or CSV."""
        return self._post(
            "/query",
            {"q": q, "format": format, "limit": limit, "offset": offset},
        )

    def identify(
        self,
        user_id: str,
        *,
        device_id: str | None = None,
        user_properties: dict[str, Any] | None = None,
        user_property_ops: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Bind device to user and/or set profile properties.

        Identify counts against the same per-instance rate limiter as
        ``track`` so a remount loop or startup loop can't open unbounded
        identify requests. When the limiter rejects the call,
        :class:`RateLimitedError` is raised.
        """
        reason = self._limiter.allow()
        if reason is not DropReason.NONE:
            raise RateLimitedError(reason)

        body: dict[str, Any] = {"user_id": user_id}
        if device_id is not None:
            body["device_id"] = device_id
        if user_properties is not None:
            body["user_properties"] = user_properties
        if user_property_ops is not None:
            body["user_property_ops"] = user_property_ops
        self._user_id = user_id
        if device_id:
            self._device_id = device_id
        self._choice_subject_unit = "user_id"
        return self._post("/identify", body)

    def rate_limit_stats(self) -> RateLimitStats:
        """Return a snapshot of per-instance rate limiter drop counters."""
        return self._limiter.stats()

    def visitor(self, device_id: str | None = None) -> str:
        """Use the current anonymous visitor as the assignment unit for ``choice``."""
        if device_id is not None:
            if not device_id:
                raise ValueError("wirelog: visitor requires non-empty device_id")
            self._device_id = device_id
        elif not self._device_id:
            self._device_id = uuid.uuid4().hex[:24]
        self._choice_subject_unit = "device_id"
        return self._device_id

    def choice(
        self,
        choice_key: str,
        variants: list[Any],
        **options: Any,
    ) -> Any:
        """Resolve a local choice and return only the selected value."""
        return self.assignment(choice_key, variants, **options).get("value")

    async def choice_async(
        self,
        choice_key: str,
        variants: list[Any],
        **options: Any,
    ) -> Any:
        """Async convenience wrapper for callers that prefer awaitable choices."""
        return self.choice(choice_key, variants, **options)

    def assignment(
        self,
        choice_key: str,
        variants: list[Any],
        *,
        subject: dict[str, Any] | None = None,
        unit: str | None = None,
        seed: str | None = None,
        choice_seed: str | None = None,
        version: str | int | None = None,
        salt: str | None = None,
        weights: list[float] | None = None,
        allocation: float = 100,
        fallback: Any = _MISSING,
        expose: bool = True,
        environment: str | None = None,
    ) -> dict[str, Any]:
        """Resolve a local choice and return the full assignment packet."""
        assignment = self._evaluate_choice(
            choice_key,
            variants,
            subject or {},
            unit,
            seed or choice_seed or self.choice_seed or self.api_key,
            version,
            salt,
            weights,
            allocation,
            fallback,
            environment or self.environment,
        )
        if expose:
            self.expose(assignment, subject or {})
        return assignment

    def expose(
        self,
        assignment: dict[str, Any],
        subject: dict[str, Any] | None = None,
    ) -> bool:
        """Log an explicit choice exposure through the existing event queue."""
        if not assignment.get("exposure_allowed") or not assignment.get("choice_key"):
            return False
        subject = subject or {}
        unit = _string(assignment.get("randomization_unit"))
        user_id = _string(subject.get("user_id"))
        device_id = _string(subject.get("device_id"))
        session_id = _string(subject.get("session_id"))
        if not user_id and unit == "user_id":
            user_id = self._user_id or ""
        if not device_id and unit == "device_id":
            device_id = self._device_id or ""
        self.track(
            "wirelog.exposure",
            user_id=user_id or None,
            device_id=device_id or None,
            session_id=session_id or None,
            event_properties=_choice_exposure_props(
                assignment,
                _string(assignment.get("environment_key")) or self.environment,
            ),
            insert_id=_string(assignment.get("assignment_id")) or None,
        )
        with self._stats_lock:
            self._sdk_stats["exposure_count"] += 1
        return True

    def choice_stats(self) -> dict[str, int]:
        """Return local choice exposure counters."""
        with self._stats_lock:
            return dict(self._sdk_stats)

    def flush(self) -> None:
        """Flush all buffered events. Blocks until the queue is drained.

        No-op in sync mode or when disabled.
        """
        if not self._async or self.disabled or self._closed:
            return
        self._flush_event.set()
        # Wait for the queue to drain.
        self._queue.join()

    def close(self) -> None:
        """Flush remaining events and stop the background thread.

        Idempotent — safe to call multiple times.
        """
        if self._closed:
            return
        self._closed = True
        if not self._async or self.disabled:
            return
        # Send sentinel to stop the worker.
        self._queue.put(None)
        self._flush_event.set()
        self._thread.join(timeout=10.0)

    def _evaluate_choice(
        self,
        choice_key: str,
        raw_variants: list[Any],
        subject: dict[str, Any],
        unit: str | None,
        project_seed: str,
        version: str | int | None,
        salt: str | None,
        weights: list[float] | None,
        allocation: float,
        fallback: Any,
        environment: str,
    ) -> dict[str, Any]:
        variants = _normalize_choice_variants(raw_variants, weights)
        fallback_value = (
            fallback
            if fallback is not _MISSING
            else variants[0]["value"]
            if variants
            else None
        )
        if not choice_key or not variants:
            return {
                "choice_key": choice_key,
                "value": fallback_value,
                "reason": "invalid_choice",
                "exposure_allowed": False,
            }
        resolved = self._resolve_choice_subject(subject, unit)
        if not resolved or not resolved["key"]:
            raise ValueError(
                "wirelog.choice requires wirelog.identify(user_id), "
                "wirelog.visitor(), or an explicit subject before assignment"
            )

        subject_key = resolved["key"]
        self._warn_choice_unit_change(choice_key, resolved["unit"])
        choice_salt = salt or choice_key
        choice_version = _choice_version(variants, version, choice_salt)
        allocation_bucket = _bucket(
            project_seed,
            environment,
            choice_key,
            f"{choice_salt}:allocation",
            subject_key,
        )
        if not _in_allocation(allocation_bucket, allocation):
            return {
                "choice_key": choice_key,
                "value": fallback_value,
                "reason": "not_allocated",
                "choice_version": choice_version,
                "environment_key": environment,
                "allocation_key": choice_key,
                "randomization_unit": resolved["unit"],
                "subject_key_hash": _subject_hash(subject_key),
                "exposure_allowed": False,
            }

        selected = _pick_variant(
            variants,
            _bucket(
                project_seed,
                environment,
                choice_key,
                f"{choice_salt}:variant",
                subject_key,
            ),
        )
        if not selected:
            return {
                "choice_key": choice_key,
                "value": fallback_value,
                "reason": "default",
                "choice_version": choice_version,
                "environment_key": environment,
                "allocation_key": choice_key,
                "randomization_unit": resolved["unit"],
                "subject_key_hash": _subject_hash(subject_key),
                "exposure_allowed": False,
            }

        return {
            "choice_key": choice_key,
            "value": selected["value"],
            "variant_key": selected["key"],
            "variant_weight": selected["weight"],
            "reason": "client_choice",
            "choice_version": choice_version,
            "environment_key": environment,
            "assignment_id": _choice_assignment_id(
                project_seed,
                environment,
                choice_key,
                choice_version,
                subject_key,
            ),
            "allocation_key": choice_key,
            "randomization_unit": resolved["unit"],
            "subject_key_hash": _subject_hash(subject_key),
            "exposure_allowed": True,
        }

    def _resolve_choice_subject(
        self,
        subject: dict[str, Any],
        unit: str | None,
    ) -> dict[str, str] | None:
        if unit:
            return {"unit": unit, "key": self._choice_subject_value(subject, unit)}
        for candidate in [
            "user_id",
            "device_id",
            "account_id",
            "org_id",
            "session_id",
            "custom_key",
        ]:
            value = _subject_value(subject, candidate)
            if value:
                return {"unit": candidate, "key": value}
        if self._choice_subject_unit:
            return {
                "unit": self._choice_subject_unit,
                "key": self._choice_subject_value(subject, self._choice_subject_unit),
            }
        return None

    def _choice_subject_value(self, subject: dict[str, Any], unit: str) -> str:
        explicit = _subject_value(subject, unit)
        if explicit:
            return explicit
        if unit in {"user", "user_id"}:
            return self._user_id or ""
        if unit in {"device", "device_id"}:
            return self._device_id or ""
        return ""

    def _warn_choice_unit_change(self, choice_key: str, unit: str) -> None:
        previous = self._choice_units.get(choice_key)
        if not previous:
            self._choice_units[choice_key] = unit
            return
        if previous == unit:
            return
        warning_key = f"{choice_key}\x1f{unit}"
        if warning_key in self._choice_unit_warnings:
            return
        self._choice_unit_warnings.add(warning_key)
        warnings.warn(
            (
                f"wirelog.choice: choice {choice_key!r} used randomization unit "
                f"{previous!r} and now {unit!r}. Use a stable unit per choice "
                "key to preserve stickiness."
            ),
            RuntimeWarning,
            stacklevel=3,
        )

    # --- Background worker ---

    def _worker(self) -> None:
        """Background thread that batches and sends events."""
        batch: list[dict[str, Any]] = []
        while True:
            # Wait for events or flush signal.
            try:
                event = self._queue.get(timeout=self._flush_interval)
                if event is None:
                    # Sentinel — flush and exit.
                    self._send_batch(batch)
                    self._queue.task_done()
                    return
                batch.append(event)
                self._queue.task_done()
            except queue.Empty:
                pass

            # Drain available events up to batch size.
            while len(batch) < self._batch_size:
                try:
                    event = self._queue.get_nowait()
                    if event is None:
                        self._send_batch(batch)
                        self._queue.task_done()
                        return
                    batch.append(event)
                    self._queue.task_done()
                except queue.Empty:
                    break

            # Flush if batch is full or interval elapsed.
            if len(batch) >= self._batch_size or self._flush_event.is_set():
                self._flush_event.clear()
                self._send_batch(batch)
                batch = []

    def _send_batch(self, events: list[dict[str, Any]]) -> None:
        """Send a batch of events with retry on transient errors."""
        if not events:
            return

        payload: dict[str, Any] = {"events": events}
        for attempt in range(_RETRY_MAX + 1):
            retry_after = 0.0
            try:
                self._post("/track", payload)
                return
            except WireLogError as e:
                if not _is_retryable(e.status):
                    self._report_error(e)
                    return
                if attempt >= _RETRY_MAX:
                    self._report_error(e)
                    return
                retry_after = e.retry_after
            except (URLError, OSError) as e:
                if attempt >= _RETRY_MAX:
                    self._report_error(e)
                    return

            # L6: prefer the server-provided Retry-After when present.
            if retry_after > 0:
                delay = min(retry_after, _RETRY_MAX_DELAY_S)
            else:
                delay = min(_RETRY_BASE_S * (2**attempt), _RETRY_MAX_DELAY_S)
            time.sleep(delay)

    # --- HTTP transport ---

    def _post(self, path: str, body: dict[str, Any]) -> Any:
        """Send a POST request to the WireLog API."""
        url = f"{self.host}{path}"
        data = json.dumps(body).encode("utf-8")
        req = Request(
            url,
            data=data,
            headers={
                "Content-Type": "application/json",
                "User-Agent": f"wirelog-python/{__version__}",
                "X-API-Key": self.api_key,
            },
            method="POST",
        )
        try:
            with urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                content_type = resp.headers.get("Content-Type", "")
                if "application/json" in content_type:
                    return json.loads(raw)
                return raw.decode("utf-8")
        except HTTPError as e:
            msg = e.read().decode("utf-8", errors="replace")
            retry_after_header = e.headers.get("Retry-After") if e.headers else None
            retry_after = parse_retry_after(retry_after_header)
            raise WireLogError(e.code, msg, retry_after=retry_after) from e

    def _report_error(self, err: Exception) -> None:
        if self._on_error is not None:
            try:
                self._on_error(err)
            except Exception:  # noqa: BLE001
                pass  # never let error callback crash the worker


def _iso_now() -> str:
    """Current UTC time in ISO 8601 format."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _is_retryable(status: int) -> bool:
    return status == 429 or 500 <= status < 600


def _hash_bytes(*parts: str) -> bytes:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).digest()


def _bucket(
    project_id: str,
    environment: str,
    entity_key: str,
    salt: str,
    subject_key: str,
) -> int:
    digest = _hash_bytes(project_id, environment, entity_key, salt, subject_key)
    first64 = int.from_bytes(digest[:8], "big")
    first53 = first64 >> 11
    bucket = int((first53 / (1 << 53)) * _BUCKET_COUNT)
    return min(bucket, _BUCKET_COUNT - 1)


def _subject_hash(subject_key: str) -> str:
    return "sha256:" + hashlib.sha256(subject_key.encode("utf-8")).hexdigest()


def _choice_assignment_id(
    project_id: str,
    environment: str,
    choice_key: str,
    version: str,
    subject_key: str,
) -> str:
    digest = _hash_bytes(project_id, environment, choice_key, version, subject_key)
    return "chas_" + digest[:16].hex()


def _subject_value(subject: dict[str, Any], unit: str) -> str:
    aliases = {
        "user": "user_id",
        "device": "device_id",
        "account": "account_id",
        "org": "org_id",
        "session": "session_id",
        "thread": "thread_id",
        "request": "request_id",
        "custom": "custom_key",
    }
    key = aliases.get(unit, unit)
    if key.startswith("attr."):
        attrs = subject.get("attributes")
        if isinstance(attrs, dict):
            return _string(attrs.get(key[5:]))
        return ""
    return _string(subject.get(key))


def _choice_variant_key(value: Any, index: int) -> str:
    if isinstance(value, str) and value:
        return value
    if isinstance(value, (bool, int, float)):
        return str(value).lower() if isinstance(value, bool) else str(value)
    return f"v{index + 1}"


def _normalize_choice_variants(
    raw_variants: list[Any],
    weights: list[float] | None,
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_variants):
        value = raw
        key = ""
        weight = float(weights[index]) if weights and index < len(weights) else 0.0
        if isinstance(raw, dict) and any(k in raw for k in ["value", "payload", "key", "weight"]):
            value = raw["value"] if "value" in raw else raw.get("payload")
            key = _string(raw.get("key")) or _choice_variant_key(value, index)
            if weight == 0:
                weight = float(raw.get("weight") or 0)
        else:
            key = _choice_variant_key(value, index)
        if weight == 0:
            weight = 1.0
        normalized.append({"key": key, "value": value, "weight": weight})
    return normalized


def _choice_version(
    variants: list[dict[str, Any]],
    explicit: str | int | None,
    salt: str,
) -> str:
    if explicit not in (None, ""):
        return str(explicit)
    try:
        encoded = json.dumps(
            _stable_choice_schema(variants, salt),
            separators=(",", ":"),
            sort_keys=True,
        )
    except (TypeError, ValueError):
        encoded = str(len(variants))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:12]


def _stable_choice_schema(
    variants: list[dict[str, Any]],
    salt: str,
) -> dict[str, Any]:
    return {
        "salt": salt,
        "variants": [
            {"key": variant["key"], "weight": variant["weight"]}
            for variant in variants
        ],
    }


def _pick_variant(variants: list[dict[str, Any]], bucket: int) -> dict[str, Any] | None:
    if not variants:
        return None
    total = sum(max(float(variant.get("weight") or 0), 0) for variant in variants)
    if total <= 0:
        return None
    point = (bucket / _BUCKET_COUNT) * total
    cursor = 0.0
    for variant in variants:
        cursor += max(float(variant.get("weight") or 0), 0)
        if point < cursor:
            return variant
    return variants[-1]


def _in_allocation(bucket: int, allocation_percent: float) -> bool:
    if allocation_percent >= 100:
        return True
    if allocation_percent <= 0:
        return False
    return bucket < round((allocation_percent / 100) * _BUCKET_COUNT)


def _choice_exposure_props(
    assignment: dict[str, Any],
    environment: str,
) -> dict[str, Any]:
    return {
        "environment_key": environment,
        "choice_key": _string(assignment.get("choice_key")),
        "choice_version": _string(assignment.get("choice_version")),
        "choice_kind": "choice",
        "variant_key": _string(assignment.get("variant_key")),
        "variant_weight": str(assignment.get("variant_weight", "")),
        "randomization_unit": _string(assignment.get("randomization_unit")),
        "subject_key_hash": _string(assignment.get("subject_key_hash")),
        "assignment_id": _string(assignment.get("assignment_id")),
        "allocation_key": _string(assignment.get("allocation_key")),
        "reason": _string(assignment.get("reason")),
        "payload_hash": _payload_hash(assignment.get("value")),
    }


def _payload_hash(value: Any) -> str:
    if value is None:
        return ""
    try:
        encoded = json.dumps(value, separators=(",", ":"), sort_keys=True)
    except (TypeError, ValueError):
        return ""
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _string(value: Any) -> str:
    return value if isinstance(value, str) else ""
