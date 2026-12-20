from __future__ import annotations

import concurrent.futures
from contextvars import copy_context
from dataclasses import dataclass
import http.client
import json
import logging
import math
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable
from urllib import error, request as urllib_request

from flask import Flask, Response, g, jsonify, request
from google.auth import exceptions as google_auth_exceptions
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import id_token

from policyengine_household_common.auth import (
    Auth0JWTBearerTokenValidator,
    authenticated_auth0_client_id,
)
from policyengine_household_common.constants import COUNTRIES
from policyengine_household_common.dispatch_codec import (
    decode_dispatch_response,
    encode_dispatch_request,
)
from policyengine_household_failover.manifest import (
    FAILOVER_MANIFEST_BLOB_ENV,
    FAILOVER_MANIFEST_BUCKET_ENV,
    FailoverManifestError,
    FailoverManifestReadError,
    FailoverManifestUnavailable,
    FailoverRoutingError,
    ResolvedFailoverChannel,
    public_versions_view,
    resolve_failover_channel_for_request,
    validate_failover_manifest,
)
from policyengine_household_common.request_limits import (
    max_content_length_bytes,
)
from policyengine_household_failover.rate_limits import (
    AUTH0_CLIENT_ID_CONTEXT_KEY,
    GatewayRateLimitConfig,
    gateway_rate_limit_config_from_env,
    install_gateway_rate_limits,
    path_is_reinterpreted_by_workers,
    workers_may_skip_rate_limits,
)
from policyengine_household_failover.slack_notifications import (
    ALERT_EVENTS as SLACK_ALERT_EVENTS,
)
from policyengine_household_failover.slack_notifications import (
    notify_failover_lifecycle_event,
)
from policyengine_household_common.observability.flask import (
    init_observability,
    set_request_log_attribute,
)
from policyengine_household_common.observability.segments import SegmentName
from policyengine_observability import record_error
from policyengine_observability import record_event
from policyengine_observability import segment
from policyengine_observability import set_attribute
from policyengine_household_common.gateway import (
    VERSIONED_ENDPOINTS,
    WorkerRequest,
    WorkerResult,
    build_worker_request,
    country_and_endpoint,
    extract_requested_version,
    json_error_response,
    response_from_worker_result,
)
from policyengine_household_common.version_routing import VersionRoutingError
from policyengine_household_common.worker_dispatch import (
    GATEWAY_RATE_LIMITED_PAYLOAD_KEY,
    call_modal_function,
    call_modal_worker_dispatch,
    default_cancellation_grace_seconds,
    modal_async_abandoned_duration,
    modal_async_abandoned_elapsed,
    register_modal_abandonment_listener,
)


LOGGER = logging.getLogger(__name__)
MODAL_STATUS_URL = "https://status.modal.com/index.json"
FORCE_BACKEND_ENV = "HOUSEHOLD_FAILOVER_FORCE_BACKEND"
HEALTH_STATE_DIR_ENV = "HOUSEHOLD_FAILOVER_HEALTH_STATE_DIR"
MODAL_ENVIRONMENT_ENV = "MODAL_ENVIRONMENT"
MODAL_CANARY_APP_NAME_ENV = "HOUSEHOLD_MODAL_CANARY_APP_NAME"
MODAL_CANARY_FUNCTION_NAME_ENV = (
    "HOUSEHOLD_FAILOVER_MODAL_CANARY_FUNCTION_NAME"
)
RETRY_AFTER_SECONDS = 10
MODAL_CANARY_APP_NAME = "policyengine-household-api-canary"
MODAL_CANARY_FUNCTION_NAME = "ping"
MODAL_FAILURE_MIN_COUNT = 10
# Tier 2 (unconfirmed request-path override when the canary passes or the
# probe executor is saturated): calibrated against the 90s request timeout so
# sustained timeout waves or low-traffic overnight black-holes trip the
# circuit without false-tripping on brief 10-request bursts.
MODAL_UNCONFIRMED_FAILURE_MIN_COUNT = 15
MODAL_UNCONFIRMED_FAILURE_WINDOW_SECONDS = 300.0
MODAL_SUSTAINED_FAILURE_SECONDS = 180.0
MODAL_SUSTAINED_FAILURE_MIN_COUNT = 3
MODAL_FAILURE_RATE = 0.5
MODAL_FAILURE_WINDOW_SECONDS = 60.0
MODAL_PROBE_INTERVAL_SECONDS = 15
MODAL_STATUS_CHECK_MIN_INTERVAL_SECONDS = 60
MODAL_MIN_OPEN_SECONDS = 60.0
MODAL_RECOVERY_SUCCESSES = 3
MANIFEST_CACHE_SECONDS = 30
# Long enough to absorb a cold Modal worker's first response (container boot +
# country model load), which can take tens of seconds, without converting a
# slow-but-healthy calculation into a 503. Probe/canary timeouts stay short.
MODAL_REQUEST_TIMEOUT_SECONDS = 90.0
MODAL_PROBE_TIMEOUT_SECONDS = 5.0
MODAL_CANARY_TIMEOUT_SECONDS = 5.0
# Continuous executor saturation (or stuck abandoned async tasks) longer than
# READINESS_SATURATION_SECONDS fails /readiness_check and trips the circuit so
# traffic stops hitting a wedged worker without false-tripping on brief bursts.
# LIVENESS_SATURATION_SECONDS stays strictly above the request timeout so even
# a full wave of legitimate cold-start calculations cannot cause a crash loop.
READINESS_SATURATION_SECONDS = 30.0
LIVENESS_SATURATION_SECONDS = 120.0
CLOUD_RUN_WORKER_TIMEOUT_SECONDS = 180.0
# A fallback worker reply carries the household body base64-encoded in JSON,
# about a third larger than the body, and decoding it needs about twice the
# reply's size at its peak. The gateway (512 MiB by default, up to 32
# requests at once) answers larger replies with 503 rather than risk running
# out of memory and failing every request in progress on the instance.
FALLBACK_WORKER_REPLY_LIMIT_BYTES = 64 * 1024 * 1024
MODAL_EXECUTOR_MAX_WORKERS = 32
MODAL_PROBE_EXECUTOR_MAX_WORKERS = 8

# Real user requests to Modal run on this executor. Saturating it is a local
# capacity limit, not a Modal outage.
_MODAL_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=MODAL_EXECUTOR_MAX_WORKERS,
    thread_name_prefix="household-modal",
)
_MODAL_EXECUTOR_SEMAPHORE = threading.BoundedSemaphore(
    MODAL_EXECUTOR_MAX_WORKERS,
)

# Health probes and the canary confirmation run on a dedicated executor so they
# stay independent of request-path saturation: request load can never both
# supply Modal failure evidence and "confirm" it through the same starved
# pool, and a hung request call can never starve the probes that recover the
# circuit.
_MODAL_PROBE_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=MODAL_PROBE_EXECUTOR_MAX_WORKERS,
    thread_name_prefix="household-modal-probe",
)
_MODAL_PROBE_EXECUTOR_SEMAPHORE = threading.BoundedSemaphore(
    MODAL_PROBE_EXECUTOR_MAX_WORKERS,
)


class ModalBackendUnavailable(RuntimeError):
    pass


class ModalExecutorSaturated(ModalBackendUnavailable):
    """The gateway's own executor was full, so no Modal call was attempted."""

    pass


class FallbackBackendUnavailable(RuntimeError):
    pass


@dataclass
class ChannelCircuit:
    attempts: list[tuple[float, bool]] | None = None
    request_attempts: list[tuple[float, bool]] | None = None
    is_open: bool = False
    opened_at: float = 0.0
    last_probe_at: float = 0.0
    last_modal_status_check_at: float = 0.0
    recovery_successes: int = 0

    def __post_init__(self) -> None:
        if self.attempts is None:
            self.attempts = []
        if self.request_attempts is None:
            self.request_attempts = []


@dataclass(frozen=True)
class ModalCircuitPolicy:
    failure_min_count: int = MODAL_FAILURE_MIN_COUNT
    unconfirmed_failure_min_count: int = MODAL_UNCONFIRMED_FAILURE_MIN_COUNT
    unconfirmed_failure_window_seconds: float = (
        MODAL_UNCONFIRMED_FAILURE_WINDOW_SECONDS
    )
    sustained_failure_seconds: float = MODAL_SUSTAINED_FAILURE_SECONDS
    sustained_failure_min_count: int = MODAL_SUSTAINED_FAILURE_MIN_COUNT
    failure_rate: float = MODAL_FAILURE_RATE
    failure_window_seconds: float = MODAL_FAILURE_WINDOW_SECONDS
    min_open_seconds: float = MODAL_MIN_OPEN_SECONDS
    recovery_successes: int = MODAL_RECOVERY_SUCCESSES


class _ExecutorMonitor:
    """Tracks continuous saturation on a bounded Modal executor pool.

    Permit acquisition, release, and saturation timestamps are serialized
    under one lock so a delayed rejection can never mark an idle executor
    permanently saturated.
    """

    def __init__(
        self,
        *,
        capacity: int,
        time_source: Callable[[], float] | None = None,
        on_transition: Callable[[], None] | None = None,
    ) -> None:
        self.capacity = max(capacity, 1)
        self._time = time_source or time.monotonic
        self._on_transition = on_transition
        self._lock = threading.Lock()
        self._in_flight = 0
        self._semaphore_saturated_since: float | None = None
        self._injected_saturated_since: float | None = None

    def try_acquire(self, semaphore: threading.BoundedSemaphore) -> bool:
        notify = False
        with self._lock:
            was_saturated = self._is_marked_saturated_locked()
            if not semaphore.acquire(blocking=False):
                if self._semaphore_saturated_since is None:
                    self._semaphore_saturated_since = self._time()
                notify = not was_saturated
                acquired = False
            else:
                self._in_flight += 1
                self._semaphore_saturated_since = None
                notify = self._is_marked_saturated_locked() != was_saturated
                acquired = True
        if notify and self._on_transition is not None:
            self._on_transition()
        return acquired

    def release(
        self,
        semaphore: threading.BoundedSemaphore,
        *,
        saturated: bool = False,
    ) -> None:
        notify = False
        with self._lock:
            was_saturated = self._is_marked_saturated_locked()
            semaphore.release()
            self._in_flight = max(0, self._in_flight - 1)
            if saturated:
                if self._injected_saturated_since is None:
                    self._injected_saturated_since = self._time()
            else:
                self._injected_saturated_since = None
                if self._in_flight < self.capacity:
                    if semaphore.acquire(blocking=False):
                        semaphore.release()
                        self._semaphore_saturated_since = None
            notify = self._is_marked_saturated_locked() != was_saturated
        if notify and self._on_transition is not None:
            self._on_transition()

    def record_injected_saturation(self) -> None:
        notify = False
        with self._lock:
            was_saturated = self._is_marked_saturated_locked()
            if self._injected_saturated_since is None:
                self._injected_saturated_since = self._time()
            notify = not was_saturated
        if notify and self._on_transition is not None:
            self._on_transition()

    def _reconcile_semaphore_locked(
        self,
        semaphore: threading.BoundedSemaphore | None,
    ) -> None:
        if (
            semaphore is None
            or self._semaphore_saturated_since is None
            or self._in_flight >= self.capacity
        ):
            return
        if semaphore.acquire(blocking=False):
            semaphore.release()
            self._semaphore_saturated_since = None

    def _is_marked_saturated_locked(self) -> bool:
        return (
            self._semaphore_saturated_since is not None
            or self._injected_saturated_since is not None
        )

    def _earliest_saturated_since_locked(self) -> float | None:
        candidates = [
            ts
            for ts in (
                self._semaphore_saturated_since,
                self._injected_saturated_since,
            )
            if ts is not None
        ]
        return min(candidates) if candidates else None

    def is_saturated(
        self,
        semaphore: threading.BoundedSemaphore | None = None,
    ) -> bool:
        with self._lock:
            self._reconcile_semaphore_locked(semaphore)
            if (
                semaphore is not None
                and self._semaphore_saturated_since is None
            ):
                if semaphore.acquire(blocking=False):
                    semaphore.release()
                else:
                    return True
            return self._is_marked_saturated_locked()

    def saturation_elapsed(
        self,
        semaphore: threading.BoundedSemaphore | None = None,
    ) -> float | None:
        """Return seconds since continuous saturation began, or None if healthy."""
        with self._lock:
            self._reconcile_semaphore_locked(semaphore)
            since = self._earliest_saturated_since_locked()
            if since is None:
                return None
            return max(0.0, self._time() - since)

    def saturation_duration(
        self,
        semaphore: threading.BoundedSemaphore | None = None,
    ) -> float:
        elapsed = self.saturation_elapsed(semaphore)
        return 0.0 if elapsed is None else elapsed

    def in_flight(self) -> int:
        with self._lock:
            return self._in_flight


class _PeerHealthStore:
    """Shares per-worker wedge timestamps across Gunicorn sibling processes.

    Active only when a health state directory is configured (for example by
    ``gateway_start.sh``). Each live worker atomically publishes the wall-clock
    timestamps at which its local wedge conditions started, so every worker in
    a multi-worker container reports consistent readiness and liveness status
    even if only one sibling is wedged.
    """

    def __init__(
        self,
        directory: Path | str,
        *,
        pid: int | None = None,
        wall_clock: Callable[[], float] | None = None,
        is_pid_alive: Callable[[int], bool] | None = None,
    ) -> None:
        self._dir = Path(directory)
        self._pid = pid
        self._wall_clock = wall_clock or time.time
        self._is_pid_alive = is_pid_alive or _pid_is_alive
        self._lock = threading.Lock()

    def _current_pid(self) -> int:
        return os.getpid() if self._pid is None else self._pid

    def publish(
        self,
        *,
        sample: Callable[[], tuple[float | None, float | None, float | None]],
    ) -> tuple[float | None, float | None, float | None]:
        pid = self._current_pid()
        target = self._dir / f"worker-{pid}.json"
        temp = self._dir / f".worker-{pid}.{threading.get_ident()}.tmp"
        with self._lock:
            # Sample local wedge gauges inside the lock so out-of-order
            # callbacks across threads cannot overwrite a newer clear state
            # with a stale start timestamp.
            (
                request_saturated_for,
                probe_saturated_for,
                abandoned_for,
            ) = sample()
            now = self._wall_clock()
            payload = {
                "pid": pid,
                "request_saturated_since": (
                    now - request_saturated_for
                    if request_saturated_for is not None
                    else None
                ),
                "probe_saturated_since": (
                    now - probe_saturated_for
                    if probe_saturated_for is not None
                    else None
                ),
                "abandoned_since": (
                    now - abandoned_for if abandoned_for is not None else None
                ),
                "updated_at": now,
            }
            try:
                self._dir.mkdir(parents=True, exist_ok=True)
                temp.write_text(json.dumps(payload), encoding="utf-8")
                os.replace(temp, target)
            except OSError:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass
                LOGGER.debug("Failed to publish peer gateway health state")
            return (
                request_saturated_for,
                probe_saturated_for,
                abandoned_for,
            )

    def peer_wedge_reason(self, threshold_seconds: float) -> str | None:
        my_pid = self._current_pid()
        now = self._wall_clock()
        try:
            entries = list(self._dir.glob("worker-*.json"))
        except OSError:
            return None
        for entry in entries:
            try:
                data = json.loads(entry.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            peer_pid = data.get("pid")
            if not isinstance(peer_pid, int) or peer_pid == my_pid:
                continue
            if not self._is_pid_alive(peer_pid):
                try:
                    entry.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            for key, label in (
                (
                    "request_saturated_since",
                    f"Sibling gateway worker {peer_pid} request executor has been saturated",
                ),
                (
                    "probe_saturated_since",
                    f"Sibling gateway worker {peer_pid} probe executor has been saturated",
                ),
                (
                    "abandoned_since",
                    f"Sibling gateway worker {peer_pid} has abandoned Modal tasks stuck",
                ),
            ):
                since = data.get(key)
                if isinstance(since, (int, float)) and math.isfinite(since):
                    duration = max(0.0, now - float(since))
                    if duration >= threshold_seconds:
                        return f"{label} for {duration:.1f}s"
        return None


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class CircuitRegistry:
    def __init__(
        self,
        *,
        time_source: Callable[[], float] | None = None,
    ) -> None:
        self._time = time_source or time.monotonic
        self._circuits = {
            "current": ChannelCircuit(),
            "frontier": ChannelCircuit(),
        }
        self._lock = threading.Lock()

    def now(self) -> float:
        return self._time()

    def state(self, channel: str) -> ChannelCircuit:
        with self._lock:
            return self._circuits[channel]

    def primary_state(self, channel: str) -> str:
        return "unhealthy" if self.state(channel).is_open else "healthy"

    def is_open(self, channel: str) -> bool:
        return self.state(channel).is_open

    def should_probe(self, channel: str) -> bool:
        circuit = self.state(channel)
        return (
            self._time() - circuit.last_probe_at
            >= MODAL_PROBE_INTERVAL_SECONDS
        )

    def record_probe_attempt(self, channel: str) -> None:
        with self._lock:
            self._circuits[channel].last_probe_at = self._time()

    def _request_retention_window(self, policy: ModalCircuitPolicy) -> float:
        # Retain headroom past sustained_failure_seconds so the oldest failure
        # in a sustained cadence is not trimmed before the trailing span reaches
        # sustained_failure_seconds (even when sustained_failure_seconds >=
        # unconfirmed_failure_window_seconds or now advances past t_last on a
        # real monotonic clock).
        return max(
            policy.unconfirmed_failure_window_seconds,
            policy.sustained_failure_seconds * 2.0,
        )

    def record_success(
        self,
        channel: str,
        policy: ModalCircuitPolicy,
        *,
        source: str = "request",
    ) -> None:
        with self._lock:
            circuit = self._circuits[channel]
            now = self._time()
            circuit.attempts.append((now, True))
            self._trim_attempt_list(
                circuit.attempts, now, policy.failure_window_seconds
            )
            if source == "request":
                circuit.request_attempts.append((now, True))
                self._trim_attempt_list(
                    circuit.request_attempts,
                    now,
                    self._request_retention_window(policy),
                )
            circuit.recovery_successes = 0

    def record_failure(
        self,
        channel: str,
        policy: ModalCircuitPolicy,
        *,
        source: str = "request",
    ) -> bool:
        with self._lock:
            circuit = self._circuits[channel]
            now = self._time()
            circuit.attempts.append((now, False))
            circuit.recovery_successes = 0
            self._trim_attempt_list(
                circuit.attempts, now, policy.failure_window_seconds
            )
            if source == "request":
                circuit.request_attempts.append((now, False))
                self._trim_attempt_list(
                    circuit.request_attempts,
                    now,
                    self._request_retention_window(policy),
                )
            if circuit.is_open:
                return False
            return self._threshold_reached(circuit.attempts, policy)

    def open(self, channel: str) -> bool:
        with self._lock:
            circuit = self._circuits[channel]
            was_open = circuit.is_open
            circuit.is_open = True
            if not was_open:
                circuit.opened_at = self._time()
                circuit.recovery_successes = 0
            return not was_open

    def unconfirmed_threshold_reached(
        self,
        channel: str,
        policy: ModalCircuitPolicy,
    ) -> bool:
        with self._lock:
            circuit = self._circuits[channel]
            now = self._time()
            self._trim_attempt_list(
                circuit.request_attempts,
                now,
                self._request_retention_window(policy),
            )
            if circuit.is_open:
                return False
            req_attempts = circuit.request_attempts or []
            window_cutoff = now - policy.unconfirmed_failure_window_seconds
            window_attempts = [
                attempt
                for attempt in req_attempts
                if attempt[0] >= window_cutoff
            ]
            if self._threshold_reached(
                window_attempts,
                policy,
                min_failures=max(
                    policy.unconfirmed_failure_min_count,
                    policy.failure_min_count,
                ),
            ):
                return True
            # Low-traffic sustained black-hole: examine the trailing
            # consecutive-failure suffix after the last request success so a
            # pre-outage success does not delay failover while ancient blips
            # separated by hours still expire out of the retention window.
            trailing_failures: list[float] = []
            for ts, succeeded in reversed(req_attempts):
                if succeeded:
                    break
                trailing_failures.append(ts)
            if (
                len(trailing_failures) >= policy.sustained_failure_min_count
                and trailing_failures[0] - trailing_failures[-1]
                >= policy.sustained_failure_seconds
            ):
                return True
            return False

    def ready_for_recovery_probe(
        self,
        channel: str,
        policy: ModalCircuitPolicy,
    ) -> bool:
        with self._lock:
            circuit = self._circuits[channel]
            return (
                circuit.is_open
                and self._time() - circuit.opened_at >= policy.min_open_seconds
            )

    def record_recovery_success(
        self,
        channel: str,
        policy: ModalCircuitPolicy,
    ) -> bool:
        with self._lock:
            circuit = self._circuits[channel]
            circuit.recovery_successes += 1
            if circuit.recovery_successes < policy.recovery_successes:
                return False
            now = self._time()
            circuit.is_open = False
            circuit.opened_at = 0.0
            circuit.recovery_successes = 0
            circuit.attempts.clear()
            circuit.attempts.append((now, True))
            circuit.request_attempts.clear()
            return True

    def record_recovery_failure(self, channel: str) -> None:
        with self._lock:
            self._circuits[channel].recovery_successes = 0

    def should_check_modal_status(self, channel: str) -> bool:
        with self._lock:
            circuit = self._circuits[channel]
            return (
                self._time() - circuit.last_modal_status_check_at
                >= MODAL_STATUS_CHECK_MIN_INTERVAL_SECONDS
            )

    def record_modal_status_check(self, channel: str) -> None:
        with self._lock:
            self._circuits[channel].last_modal_status_check_at = self._time()

    def _threshold_reached(
        self,
        attempts: list[tuple[float, bool]] | None,
        policy: ModalCircuitPolicy,
        *,
        min_failures: int | None = None,
    ) -> bool:
        entries = attempts or []
        failures = sum(1 for _, succeeded in entries if not succeeded)
        required_failures = (
            policy.failure_min_count if min_failures is None else min_failures
        )
        if failures < required_failures:
            return False
        return failures / len(entries) >= policy.failure_rate

    def _trim_attempt_list(
        self,
        attempts: list[tuple[float, bool]] | None,
        now: float,
        window_seconds: float,
    ) -> None:
        if attempts is None:
            return
        cutoff = now - window_seconds
        attempts[:] = [attempt for attempt in attempts if attempt[0] >= cutoff]


class GcsFailoverManifestLoader:
    def __init__(
        self,
        *,
        bucket_name: str | None = None,
        blob_name: str | None = None,
        cache_seconds: int = MANIFEST_CACHE_SECONDS,
        time_source: Callable[[], float] | None = None,
        fetch: Callable[[], Any] | None = None,
    ) -> None:
        self.bucket_name = bucket_name or os.getenv(
            FAILOVER_MANIFEST_BUCKET_ENV
        )
        self.blob_name = blob_name or os.getenv(
            FAILOVER_MANIFEST_BLOB_ENV,
            "failover-manifest.json",
        )
        self.cache_seconds = cache_seconds
        self._time = time_source or time.monotonic
        self._fetch = fetch
        self._cached_manifest: dict[str, Any] | None = None
        self._cached_at = 0.0

    def __call__(self) -> dict[str, Any]:
        now = self._time()
        if self._cached_manifest and (
            now - self._cached_at < self.cache_seconds
        ):
            return self._cached_manifest
        try:
            manifest = validate_failover_manifest(self._download_manifest())
            self._cached_manifest = manifest
            self._cached_at = now
            return manifest
        except Exception as exc:
            if self._cached_manifest is not None:
                # A transient GCS/read error shouldn't turn into request-wide
                # 503s. Serve the last-known-good manifest and revalidate it on
                # the next cache window rather than hammering GCS per request.
                self._cached_at = now
                LOGGER.warning(
                    "Failed to refresh Cloud Run failover manifest; serving "
                    "last-known-good manifest",
                    exc_info=True,
                )
                return self._cached_manifest
            raise FailoverManifestReadError(
                "Could not read Cloud Run failover manifest"
            ) from exc

    def _download_manifest(self) -> Any:
        if self._fetch is not None:
            return self._fetch()
        if not self.bucket_name:
            raise ValueError(f"{FAILOVER_MANIFEST_BUCKET_ENV} must be set")

        from google.cloud import storage

        client = storage.Client()
        blob = client.bucket(self.bucket_name).blob(self.blob_name)
        return json.loads(blob.download_as_text())


def create_gateway_app(
    *,
    manifest_loader: Callable[[], dict[str, Any]] | None = None,
    modal_request: Callable[[str, WorkerRequest], Response] | None = None,
    modal_health_probe: Callable[[str], None] | None = None,
    modal_canary_probe: Callable[[], None] | None = None,
    fallback_request: (
        Callable[[ResolvedFailoverChannel, WorkerRequest], Response] | None
    ) = None,
    modal_status_checker: Callable[[], dict[str, Any]] | None = None,
    fallback_warmup: Callable[[ResolvedFailoverChannel], None] | None = None,
    circuit_registry: CircuitRegistry | None = None,
    circuit_policy: ModalCircuitPolicy | None = None,
    modal_timeout_seconds: float | None = None,
    modal_request_timeout_seconds: float | None = None,
    modal_probe_timeout_seconds: float | None = None,
    modal_canary_timeout_seconds: float | None = None,
    readiness_saturation_seconds: float | None = None,
    liveness_saturation_seconds: float | None = None,
    peer_health_store: _PeerHealthStore | None = None,
    client_id_attributor: Callable[[str | None], str | None] | None = None,
    rate_limit_config: GatewayRateLimitConfig | None = None,
) -> Flask:
    app = Flask(__name__)
    init_observability(app, service_role="failover_gateway")
    # Reject oversized request bodies before buffering them via
    # ``request.get_data()`` on a small gateway container.
    app.config["MAX_CONTENT_LENGTH"] = max_content_length_bytes()
    load_manifest = manifest_loader or GcsFailoverManifestLoader()
    call_fallback = fallback_request or call_cloud_run_worker
    check_modal_status = modal_status_checker or fetch_modal_status
    warm_fallback = fallback_warmup or warm_cloud_run_worker
    attribute_client_id = (
        client_id_attributor or _configured_auth0_client_id_attributor()
    )
    circuits = circuit_registry or CircuitRegistry()
    policy = circuit_policy or modal_circuit_policy_from_env()
    rate_limits = rate_limit_config or gateway_rate_limit_config_from_env()
    request_timeout = (
        _positive_finite_float(
            modal_request_timeout_seconds,
            "modal_request_timeout_seconds",
        )
        if modal_request_timeout_seconds is not None
        else _modal_operation_timeout_seconds(
            "HOUSEHOLD_FAILOVER_MODAL_REQUEST_TIMEOUT_SECONDS",
            MODAL_REQUEST_TIMEOUT_SECONDS,
            legacy_timeout_seconds=modal_timeout_seconds,
        )
    )
    canary_timeout = (
        _positive_finite_float(
            modal_canary_timeout_seconds,
            "modal_canary_timeout_seconds",
        )
        if modal_canary_timeout_seconds is not None
        else _operation_timeout_seconds(
            "HOUSEHOLD_FAILOVER_MODAL_CANARY_TIMEOUT_SECONDS",
            MODAL_CANARY_TIMEOUT_SECONDS,
        )
    )
    probe_timeout = (
        _positive_finite_float(
            modal_probe_timeout_seconds,
            "modal_probe_timeout_seconds",
        )
        if modal_probe_timeout_seconds is not None
        else _modal_operation_timeout_seconds(
            "HOUSEHOLD_FAILOVER_MODAL_PROBE_TIMEOUT_SECONDS",
            MODAL_PROBE_TIMEOUT_SECONDS,
            legacy_timeout_seconds=modal_timeout_seconds,
        )
    )
    readiness_saturation_timeout = (
        _positive_finite_float(
            readiness_saturation_seconds,
            "readiness_saturation_seconds",
        )
        if readiness_saturation_seconds is not None
        else _operation_timeout_seconds(
            "HOUSEHOLD_FAILOVER_READINESS_SATURATION_SECONDS",
            READINESS_SATURATION_SECONDS,
        )
    )
    configured_liveness_saturation = (
        _positive_finite_float(
            liveness_saturation_seconds,
            "liveness_saturation_seconds",
        )
        if liveness_saturation_seconds is not None
        else _operation_timeout_seconds(
            "HOUSEHOLD_FAILOVER_LIVENESS_SATURATION_SECONDS",
            max(LIVENESS_SATURATION_SECONDS, request_timeout + 30.0),
        )
    )
    # Keep the liveness wedge threshold strictly above both readiness and the
    # resolved request timeout + cancellation grace so legitimate slow
    # calculations cannot trigger a container restart loop even under custom
    # env overrides.
    min_safe_liveness = max(
        readiness_saturation_timeout,
        request_timeout + default_cancellation_grace_seconds(request_timeout),
    )
    liveness_saturation_timeout = max(
        configured_liveness_saturation,
        min_safe_liveness,
    )

    # The resolved deadlines must reach the Modal SDK calls themselves, not
    # just the executor-side result wait: a dispatch without its own deadline
    # blocks an executor thread forever when the control-plane connection
    # black-holes, and each hung call permanently leaks one of the
    # MODAL_EXECUTOR_MAX_WORKERS slots until the pool saturates (#1633).
    def _call_modal_with_deadline(
        app_name: str, payload: WorkerRequest
    ) -> Response:
        return call_modal_worker(
            app_name,
            payload,
            timeout_seconds=request_timeout,
        )

    def _probe_modal_with_deadline(app_name: str) -> None:
        probe_modal_worker(app_name, timeout_seconds=probe_timeout)

    def _probe_canary_with_deadline() -> None:
        probe_modal_canary(timeout_seconds=canary_timeout)

    call_modal = modal_request or _call_modal_with_deadline
    probe_modal = modal_health_probe or _probe_modal_with_deadline
    probe_canary = modal_canary_probe or _probe_canary_with_deadline

    health_state_dir = os.getenv(HEALTH_STATE_DIR_ENV, "").strip()
    peer_health = peer_health_store or (
        _PeerHealthStore(health_state_dir) if health_state_dir else None
    )

    request_monitor: _ExecutorMonitor
    probe_monitor: _ExecutorMonitor

    def _sample_local_wedge() -> tuple[
        float | None, float | None, float | None
    ]:
        abandoned_elapsed = modal_async_abandoned_elapsed()
        if abandoned_elapsed is None:
            abandoned_fallback = modal_async_abandoned_duration()
            abandoned_elapsed = (
                abandoned_fallback if abandoned_fallback > 0 else None
            )
        return (
            request_monitor.saturation_elapsed(_MODAL_EXECUTOR_SEMAPHORE),
            probe_monitor.saturation_elapsed(_MODAL_PROBE_EXECUTOR_SEMAPHORE),
            abandoned_elapsed,
        )

    def _publish_peer_health() -> None:
        if peer_health is None:
            return
        peer_health.publish(sample=_sample_local_wedge)

    request_monitor = _ExecutorMonitor(
        capacity=MODAL_EXECUTOR_MAX_WORKERS,
        time_source=circuits.now,
        on_transition=_publish_peer_health,
    )
    probe_monitor = _ExecutorMonitor(
        capacity=MODAL_PROBE_EXECUTOR_MAX_WORKERS,
        time_source=circuits.now,
        on_transition=_publish_peer_health,
    )
    if peer_health is not None:
        # Keep the weak listener alive for the lifetime of this Flask app so
        # abandonment starts/completions immediately refresh peer health state
        # without waiting for a probe to land on this worker.
        app.extensions["policyengine_peer_health_publisher"] = (
            _publish_peer_health
        )
        register_modal_abandonment_listener(_publish_peer_health)

    def _gateway_wedge_reason(threshold_seconds: float) -> str | None:
        if peer_health is not None:
            request_elapsed, probe_elapsed, abandoned_elapsed = (
                peer_health.publish(sample=_sample_local_wedge)
            )
        else:
            request_elapsed, probe_elapsed, abandoned_elapsed = (
                _sample_local_wedge()
            )
        abandoned_for = (
            abandoned_elapsed if abandoned_elapsed is not None else 0.0
        )
        if (
            request_elapsed is not None
            and request_elapsed >= threshold_seconds
        ):
            return (
                "Modal request executor has been saturated for "
                f"{request_elapsed:.1f}s"
            )
        if probe_elapsed is not None and probe_elapsed >= threshold_seconds:
            return (
                "Modal probe executor has been saturated for "
                f"{probe_elapsed:.1f}s"
            )
        if abandoned_for >= threshold_seconds:
            return (
                "Modal async dispatch has abandoned tasks stuck for "
                f"{abandoned_for:.1f}s"
            )
        if peer_health is not None:
            return peer_health.peer_wedge_reason(threshold_seconds)
        return None

    @app.before_request
    def _reject_paths_workers_would_route_differently() -> Response | None:
        if not path_is_reinterpreted_by_workers(request.path):
            return None
        return json_error_response(
            "Request path contains an encoded '?', '#' or control character",
            400,
            code="invalid_path",
        )

    @app.before_request
    def _set_authenticated_client_log_attribute() -> None:
        authorization = request.headers.get("Authorization")
        if not authorization:
            return
        try:
            client_id = attribute_client_id(authorization)
        except Exception:
            LOGGER.warning("Auth0 client ID attribution failed")
            return
        if client_id:
            set_request_log_attribute("auth0_client_id", client_id)
            # The rate limiter counts authenticated callers by this ID.
            setattr(g, AUTH0_CLIENT_ID_CONTEXT_KEY, client_id)

    # Registered after the client ID hook above, which it reads.
    install_gateway_rate_limits(app, rate_limits)

    @app.get("/liveness_check")
    def liveness_check() -> Response:
        wedge_reason = _gateway_wedge_reason(liveness_saturation_timeout)
        if wedge_reason is not None:
            LOGGER.warning("Gateway liveness check failed: %s", wedge_reason)
            return _gateway_unavailable_response(wedge_reason)
        return Response("OK", status=200, mimetype="text/plain")

    @app.get("/readiness_check")
    def readiness_check() -> Response:
        try:
            manifest = validate_failover_manifest(load_manifest())
        except FailoverManifestError as exc:
            return _gateway_unavailable_response(str(exc))
        if not manifest["channels"].get("current"):
            return _gateway_unavailable_response(
                "No current failover channel is configured"
            )
        wedge_reason = _gateway_wedge_reason(readiness_saturation_timeout)
        if wedge_reason is not None:
            LOGGER.warning("Gateway readiness check failed: %s", wedge_reason)
            return _gateway_unavailable_response(wedge_reason)
        return Response("OK", status=200, mimetype="text/plain")

    @app.get("/versions")
    def versions() -> Response:
        try:
            return jsonify(public_versions_view(load_manifest()))
        except FailoverManifestError as exc:
            return _gateway_unavailable_response(str(exc))

    @app.get("/versions/<country_id>")
    def country_versions(country_id: str) -> Response:
        if country_id not in COUNTRIES:
            return json_error_response(
                f"Unsupported country `{country_id}`", 404
            )

        try:
            manifest = validate_failover_manifest(load_manifest())
        except FailoverManifestError as exc:
            return _gateway_unavailable_response(str(exc))
        versions_by_channel = {}
        for channel, reference in manifest["channels"].items():
            if reference:
                versions_by_channel[channel] = reference[
                    "package_versions"
                ].get(country_id)
        return jsonify(versions_by_channel)

    @app.route(
        "/",
        defaults={"path": ""},
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    )
    @app.route(
        "/<path:path>",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    )
    def route_request(path: str) -> Response:
        country_id, endpoint = country_and_endpoint(path)
        body = request.get_data()
        set_attribute("country_id", country_id)
        set_attribute("endpoint", endpoint)

        try:
            with segment(SegmentName.MANIFEST_LOAD):
                manifest = validate_failover_manifest(load_manifest())
        except FailoverManifestError as exc:
            record_error(exc, handled=True, status_code=503)
            return _gateway_unavailable_response(str(exc))

        try:
            with segment(SegmentName.VERSION_RESOLUTION):
                if country_id and endpoint in VERSIONED_ENDPOINTS:
                    body, requested_version = extract_requested_version(body)
                else:
                    requested_version = "current"
                resolved = resolve_failover_channel_for_request(
                    manifest,
                    country_id=country_id,
                    requested_version=requested_version,
                )
            set_attribute("requested_version", resolved.requested_version)
            set_attribute("resolved_channel", resolved.channel)
            payload = build_worker_request(
                request,
                path=path,
                body=body,
                route=resolved,
            )
            # Workers skip their own limits, which cannot tell callers apart,
            # only for requests counted per caller above.
            if workers_may_skip_rate_limits(rate_limits):
                payload[GATEWAY_RATE_LIMITED_PAYLOAD_KEY] = True
            response, backend = _route_to_backend(
                resolved,
                payload,
                circuits=circuits,
                policy=policy,
                call_modal=call_modal,
                probe_modal=probe_modal,
                probe_canary=probe_canary,
                call_fallback=call_fallback,
                check_modal_status=check_modal_status,
                warm_fallback=warm_fallback,
                modal_request_timeout_seconds=request_timeout,
                modal_probe_timeout_seconds=probe_timeout,
                modal_canary_timeout_seconds=canary_timeout,
                request_monitor=request_monitor,
                probe_monitor=probe_monitor,
                readiness_saturation_seconds=readiness_saturation_timeout,
            )
            set_attribute("backend", backend)
            return _with_gateway_headers(
                response,
                backend=backend,
                channel=resolved.channel,
                primary_state=circuits.primary_state(resolved.channel),
            )
        except FailoverManifestUnavailable as exc:
            record_error(exc, handled=True, status_code=503)
            return _gateway_unavailable_response(str(exc))
        except (FailoverRoutingError, VersionRoutingError) as exc:
            status_code = getattr(exc, "status_code", 400)
            record_error(
                exc,
                handled=True,
                status_code=status_code,
                include_stack=False,
            )
            return json_error_response(
                str(exc),
                status_code,
                code=getattr(exc, "code", None),
                requested_version=getattr(exc, "requested_version", None),
                country_id=getattr(exc, "country_id", None),
                available_versions=getattr(exc, "available_versions", None),
            )

    return app


def _configured_auth0_client_id_attributor() -> Callable[
    [str | None], str | None
]:
    domain = os.getenv("AUTH0_ADDRESS_NO_DOMAIN", "")
    audience = os.getenv("AUTH0_AUDIENCE_NO_DOMAIN", "")
    if not domain or not audience:
        return lambda _authorization: None

    validator = Auth0JWTBearerTokenValidator(domain, audience)

    def attribute_client_id(authorization: str | None) -> str | None:
        return authenticated_auth0_client_id(authorization, validator)

    return attribute_client_id


def call_modal_worker(
    app_name: str,
    payload: WorkerRequest,
    *,
    timeout_seconds: float | None = None,
) -> Response:
    return response_from_worker_result(
        _call_modal_worker_dispatch(
            app_name,
            payload,
            timeout_seconds=timeout_seconds,
        )
    )


def probe_modal_worker(
    app_name: str,
    *,
    timeout_seconds: float | None = None,
) -> None:
    result = _call_modal_worker_dispatch(
        app_name,
        {
            "method": "GET",
            "path": "/liveness_check",
            "query_string": "",
            "headers": {},
            "body": b"",
        },
        timeout_seconds=timeout_seconds,
    )
    if int(result["status_code"]) != 200:
        raise ModalBackendUnavailable("Modal worker liveness check failed")


def probe_modal_canary(*, timeout_seconds: float | None = None) -> None:
    import modal

    app_name = os.getenv(MODAL_CANARY_APP_NAME_ENV, MODAL_CANARY_APP_NAME)
    function_name = os.getenv(
        MODAL_CANARY_FUNCTION_NAME_ENV,
        MODAL_CANARY_FUNCTION_NAME,
    )
    try:
        with segment(SegmentName.MODAL_WORKER_LOOKUP, backend="modal"):
            canary_function = _modal_lookup(
                modal.Function.from_name,
                app_name,
                function_name,
            )
        with segment(SegmentName.MODAL_REMOTE_EXECUTION, backend="modal"):
            result = call_modal_function(
                canary_function,
                timeout_seconds=timeout_seconds,
            )
    except Exception as exc:
        raise ModalBackendUnavailable(str(exc)) from exc
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise ModalBackendUnavailable("Modal canary returned unhealthy result")


def _call_modal_worker_dispatch(
    app_name: str,
    payload: WorkerRequest,
    *,
    timeout_seconds: float | None = None,
) -> WorkerResult:
    environment = os.getenv(MODAL_ENVIRONMENT_ENV, "").strip()
    try:
        return call_modal_worker_dispatch(
            app_name,
            payload,
            environment_name=environment or None,
            timeout_seconds=timeout_seconds,
        )
    except Exception as exc:
        raise ModalBackendUnavailable(str(exc)) from exc


def call_cloud_run_worker(
    resolved: ResolvedFailoverChannel,
    payload: WorkerRequest,
) -> Response:
    dispatch_url = _join_url(
        resolved.cloud_run_worker_url,
        "/_internal/dispatch",
    )
    body = json.dumps(encode_dispatch_request(payload)).encode("utf-8")
    try:
        with segment(SegmentName.CLOUD_RUN_AUTH, backend="cloud_run"):
            headers = {
                "Content-Type": "application/json",
                **_cloud_run_auth_header(resolved.cloud_run_worker_url),
            }
        req = urllib_request.Request(
            dispatch_url,
            data=body,
            headers=headers,
            method="POST",
        )
        with segment(SegmentName.CLOUD_RUN_HTTP_REQUEST, backend="cloud_run"):
            with urllib_request.urlopen(
                req,
                timeout=_operation_timeout_seconds(
                    "HOUSEHOLD_FAILOVER_CLOUD_RUN_WORKER_TIMEOUT_SECONDS",
                    CLOUD_RUN_WORKER_TIMEOUT_SECONDS,
                ),
            ) as response:
                response_payload = _read_fallback_reply(response)
        with segment(
            SegmentName.CLOUD_RUN_RESPONSE_DECODE, backend="cloud_run"
        ):
            dispatch_result = decode_dispatch_response(response_payload)
    except (
        OSError,
        error.HTTPError,
        error.URLError,
        google_auth_exceptions.GoogleAuthError,
        http.client.HTTPException,
        json.JSONDecodeError,
        UnicodeDecodeError,
        ValueError,
    ) as exc:
        raise FallbackBackendUnavailable(str(exc)) from exc
    return response_from_worker_result(dispatch_result)


def _read_fallback_reply(response: Any) -> Any:
    reply_bytes = response.read(FALLBACK_WORKER_REPLY_LIMIT_BYTES + 1)
    if len(reply_bytes) > FALLBACK_WORKER_REPLY_LIMIT_BYTES:
        raise FallbackBackendUnavailable(
            "Fallback worker reply is larger than "
            f"{FALLBACK_WORKER_REPLY_LIMIT_BYTES} bytes"
        )
    reply_text = reply_bytes.decode("utf-8")
    # Release the bytes before parsing, so the reply exists in at most two
    # full copies at a time.
    del reply_bytes
    return json.loads(reply_text)


def warm_cloud_run_worker(resolved: ResolvedFailoverChannel) -> None:
    health_url = _join_url(resolved.cloud_run_worker_url, "/liveness_check")
    try:
        with segment(SegmentName.FALLBACK_WARMUP, backend="cloud_run"):
            headers = _cloud_run_auth_header(resolved.cloud_run_worker_url)
            req = urllib_request.Request(
                health_url,
                headers=headers,
                method="GET",
            )
            urllib_request.urlopen(req, timeout=5).close()
    except (
        OSError,
        error.HTTPError,
        error.URLError,
        google_auth_exceptions.GoogleAuthError,
        ValueError,
    ):
        LOGGER.info("Cloud Run fallback warmup failed", exc_info=True)


def fetch_modal_status() -> dict[str, Any]:
    with segment(SegmentName.MODAL_STATUS_CHECK, backend="modal"):
        with urllib_request.urlopen(MODAL_STATUS_URL, timeout=5) as response:
            return json.loads(response.read().decode("utf-8"))


def _route_to_backend(
    resolved: ResolvedFailoverChannel,
    payload: WorkerRequest,
    *,
    circuits: CircuitRegistry,
    policy: ModalCircuitPolicy,
    call_modal: Callable[[str, WorkerRequest], Response],
    probe_modal: Callable[[str], None],
    probe_canary: Callable[[], None],
    call_fallback: Callable[
        [ResolvedFailoverChannel, WorkerRequest], Response
    ],
    check_modal_status: Callable[[], dict[str, Any]],
    warm_fallback: Callable[[ResolvedFailoverChannel], None],
    modal_request_timeout_seconds: float,
    modal_probe_timeout_seconds: float,
    modal_canary_timeout_seconds: float,
    request_monitor: _ExecutorMonitor | None = None,
    probe_monitor: _ExecutorMonitor | None = None,
    readiness_saturation_seconds: float = READINESS_SATURATION_SECONDS,
) -> tuple[Response, str]:
    force_backend = os.getenv(FORCE_BACKEND_ENV, "").strip().lower()
    if force_backend == "cloud_run":
        _record_failover_event(
            "fallback_selected",
            reason="forced_cloud_run",
            channel=resolved.channel,
        )
        return _route_to_fallback_or_503(
            resolved,
            payload,
            call_fallback=call_fallback,
        )

    if force_backend != "modal":
        with segment(SegmentName.CIRCUIT_REFRESH, backend="modal"):
            _refresh_modal_circuit(
                resolved,
                circuits=circuits,
                policy=policy,
                probe_modal=probe_modal,
                probe_canary=probe_canary,
                check_modal_status=check_modal_status,
                warm_fallback=warm_fallback,
                modal_probe_timeout_seconds=modal_probe_timeout_seconds,
                modal_canary_timeout_seconds=modal_canary_timeout_seconds,
                request_monitor=request_monitor,
                probe_monitor=probe_monitor,
            )
        if circuits.is_open(resolved.channel):
            _record_failover_event(
                "fallback_selected",
                reason="modal_circuit_open",
                channel=resolved.channel,
            )
            return _route_to_fallback_or_503(
                resolved,
                payload,
                call_fallback=call_fallback,
            )

    try:
        with segment(SegmentName.MODAL_REQUEST, backend="modal"):
            response = _run_modal_operation(
                lambda: call_modal(resolved.modal_app_name, payload),
                timeout_seconds=modal_request_timeout_seconds,
                monitor=request_monitor,
            )
        circuits.record_success(resolved.channel, policy, source="request")
        return response, "modal"
    except ModalExecutorSaturated:
        record_event(
            "modal_executor_saturated",
            channel=resolved.channel,
            backend="none",
        )
        # Brief saturation sheds load locally without tripping the breaker.
        # Sustained saturation past the readiness threshold means this
        # worker's Modal dispatch path is wedged, so fail over instead of
        # returning 503 with primary_state=healthy indefinitely (#1633).
        if force_backend != "modal" and (
            circuits.is_open(resolved.channel)
            or (
                request_monitor is not None
                and request_monitor.saturation_duration(
                    _MODAL_EXECUTOR_SEMAPHORE
                )
                >= readiness_saturation_seconds
            )
        ):
            _log_modal_status_after_threshold(
                resolved.channel,
                circuits=circuits,
                check_modal_status=check_modal_status,
            )
            if circuits.open(resolved.channel):
                _record_failover_event(
                    "modal_circuit_opened",
                    channel=resolved.channel,
                    reason="modal_executor_saturated",
                )
                warm_fallback(resolved)
            _record_failover_event(
                "fallback_selected",
                reason="modal_executor_saturated",
                channel=resolved.channel,
            )
            return _route_to_fallback_or_503(
                resolved,
                payload,
                call_fallback=call_fallback,
            )
        return _backend_unavailable_response(resolved), "none"
    except ModalBackendUnavailable:
        record_event(
            "modal_request_failed",
            channel=resolved.channel,
            backend="modal",
        )
        if force_backend == "modal":
            return _backend_unavailable_response(resolved), "none"
        threshold_reached = circuits.record_failure(
            resolved.channel, policy, source="request"
        )
        if circuits.is_open(resolved.channel):
            _record_failover_event(
                "fallback_selected",
                reason="modal_circuit_open",
                channel=resolved.channel,
            )
            return _route_to_fallback_or_503(
                resolved,
                payload,
                call_fallback=call_fallback,
            )
        unconfirmed_reached = circuits.unconfirmed_threshold_reached(
            resolved.channel, policy
        )
        if threshold_reached or unconfirmed_reached:
            _log_modal_status_after_threshold(
                resolved.channel,
                circuits=circuits,
                check_modal_status=check_modal_status,
            )
            if _modal_canary_confirms_outage(
                probe_canary=probe_canary,
                timeout_seconds=modal_canary_timeout_seconds,
                probe_monitor=probe_monitor,
            ):
                if circuits.open(resolved.channel):
                    _record_failover_event(
                        "modal_circuit_opened",
                        channel=resolved.channel,
                    )
                    warm_fallback(resolved)
                _record_failover_event(
                    "fallback_selected",
                    reason="modal_canary_confirmed",
                    channel=resolved.channel,
                )
                return _route_to_fallback_or_503(
                    resolved,
                    payload,
                    call_fallback=call_fallback,
                )
            if circuits.is_open(resolved.channel):
                _record_failover_event(
                    "fallback_selected",
                    reason="modal_circuit_open",
                    channel=resolved.channel,
                )
                return _route_to_fallback_or_503(
                    resolved,
                    payload,
                    call_fallback=call_fallback,
                )
            if unconfirmed_reached or circuits.unconfirmed_threshold_reached(
                resolved.channel, policy
            ):
                if circuits.open(resolved.channel):
                    _record_failover_event(
                        "modal_circuit_opened",
                        channel=resolved.channel,
                        reason="sustained_request_failures",
                    )
                    warm_fallback(resolved)
                _record_failover_event(
                    "fallback_selected",
                    reason="modal_request_failures_sustained",
                    channel=resolved.channel,
                )
                return _route_to_fallback_or_503(
                    resolved,
                    payload,
                    call_fallback=call_fallback,
                )
            if circuits.is_open(resolved.channel):
                _record_failover_event(
                    "fallback_selected",
                    reason="modal_circuit_open",
                    channel=resolved.channel,
                )
                return _route_to_fallback_or_503(
                    resolved,
                    payload,
                    call_fallback=call_fallback,
                )
        if circuits.is_open(resolved.channel):
            _record_failover_event(
                "fallback_selected",
                reason="modal_circuit_open",
                channel=resolved.channel,
            )
            return _route_to_fallback_or_503(
                resolved,
                payload,
                call_fallback=call_fallback,
            )
        return _backend_unavailable_response(resolved), "none"


def _refresh_modal_circuit(
    resolved: ResolvedFailoverChannel,
    *,
    circuits: CircuitRegistry,
    policy: ModalCircuitPolicy,
    probe_modal: Callable[[str], None],
    probe_canary: Callable[[], None],
    check_modal_status: Callable[[], dict[str, Any]],
    warm_fallback: Callable[[ResolvedFailoverChannel], None],
    modal_probe_timeout_seconds: float,
    modal_canary_timeout_seconds: float,
    request_monitor: _ExecutorMonitor | None = None,
    probe_monitor: _ExecutorMonitor | None = None,
) -> None:
    if circuits.is_open(resolved.channel):
        _refresh_open_modal_circuit(
            resolved,
            circuits=circuits,
            policy=policy,
            probe_modal=probe_modal,
            probe_canary=probe_canary,
            modal_probe_timeout_seconds=modal_probe_timeout_seconds,
            modal_canary_timeout_seconds=modal_canary_timeout_seconds,
            request_monitor=request_monitor,
            probe_monitor=probe_monitor,
        )
        return

    if not circuits.should_probe(resolved.channel):
        return
    circuits.record_probe_attempt(resolved.channel)
    try:
        with segment(SegmentName.MODAL_PROBE, backend="modal"):
            _run_modal_probe(
                lambda: probe_modal(resolved.modal_app_name),
                timeout_seconds=modal_probe_timeout_seconds,
                monitor=probe_monitor,
            )
        circuits.record_success(resolved.channel, policy, source="probe")
    except ModalExecutorSaturated:
        # Could not run an independent probe; skip it without recording a
        # Modal failure on the circuit.
        return
    except ModalBackendUnavailable:
        if circuits.record_failure(resolved.channel, policy, source="probe"):
            _log_modal_status_after_threshold(
                resolved.channel,
                circuits=circuits,
                check_modal_status=check_modal_status,
            )
            if _modal_canary_confirms_outage(
                probe_canary=probe_canary,
                timeout_seconds=modal_canary_timeout_seconds,
                probe_monitor=probe_monitor,
            ):
                if circuits.open(resolved.channel):
                    _record_failover_event(
                        "modal_circuit_opened",
                        channel=resolved.channel,
                        source="probe",
                    )
                    warm_fallback(resolved)


def _refresh_open_modal_circuit(
    resolved: ResolvedFailoverChannel,
    *,
    circuits: CircuitRegistry,
    policy: ModalCircuitPolicy,
    probe_modal: Callable[[str], None],
    probe_canary: Callable[[], None],
    modal_probe_timeout_seconds: float,
    modal_canary_timeout_seconds: float,
    request_monitor: _ExecutorMonitor | None = None,
    probe_monitor: _ExecutorMonitor | None = None,
) -> None:
    if not circuits.ready_for_recovery_probe(resolved.channel, policy):
        return
    if not circuits.should_probe(resolved.channel):
        return
    # Do not close an open circuit (or emit a false "recovered" alert) while
    # the request executor itself has no free capacity to serve Modal traffic.
    if request_monitor is not None and request_monitor.is_saturated(
        _MODAL_EXECUTOR_SEMAPHORE
    ):
        return
    circuits.record_probe_attempt(resolved.channel)
    try:
        with segment(SegmentName.MODAL_CANARY, backend="modal"):
            _run_modal_probe(
                probe_canary,
                timeout_seconds=modal_canary_timeout_seconds,
                monitor=probe_monitor,
            )
        with segment(SegmentName.MODAL_PROBE, backend="modal"):
            _run_modal_probe(
                lambda: probe_modal(resolved.modal_app_name),
                timeout_seconds=modal_probe_timeout_seconds,
                monitor=probe_monitor,
            )
        if request_monitor is not None and request_monitor.is_saturated(
            _MODAL_EXECUTOR_SEMAPHORE
        ):
            return
        recovered = circuits.record_recovery_success(resolved.channel, policy)
        if recovered:
            _record_failover_event(
                "modal_circuit_recovered",
                channel=resolved.channel,
            )
    except ModalExecutorSaturated:
        # Local saturation is not Modal evidence; skip this recovery round
        # without resetting the in-progress recovery streak.
        return
    except ModalBackendUnavailable:
        circuits.record_recovery_failure(resolved.channel)


def _route_to_fallback_or_503(
    resolved: ResolvedFailoverChannel,
    payload: WorkerRequest,
    *,
    call_fallback: Callable[
        [ResolvedFailoverChannel, WorkerRequest], Response
    ],
) -> tuple[Response, str]:
    try:
        with segment(SegmentName.CLOUD_RUN_REQUEST, backend="cloud_run"):
            return call_fallback(resolved, payload), "cloud_run"
    except FallbackBackendUnavailable:
        _record_failover_event(
            "backend_unavailable",
            backend="cloud_run",
            channel=resolved.channel,
        )
        return _backend_unavailable_response(resolved), "none"


def _record_failover_event(event: str, **fields: Any) -> None:
    record_event(event, **fields)
    if event not in SLACK_ALERT_EVENTS:
        return
    try:
        notify_failover_lifecycle_event(event, **fields)
    except Exception as exc:
        LOGGER.warning(
            "Failed to submit Slack failover alert",
            extra={"error_type": type(exc).__name__},
        )


def _modal_canary_confirms_outage(
    *,
    probe_canary: Callable[[], None],
    timeout_seconds: float,
    probe_monitor: _ExecutorMonitor | None = None,
) -> bool:
    try:
        with segment(SegmentName.MODAL_CANARY, backend="modal"):
            _run_modal_probe(
                probe_canary,
                timeout_seconds=timeout_seconds,
                monitor=probe_monitor,
            )
        return False
    except ModalExecutorSaturated:
        # We could not run an independent canary check, so we cannot confirm a
        # Modal outage. Keep Modal as primary rather than opening the circuit
        # on local-saturation evidence alone.
        LOGGER.warning(
            "Modal canary executor saturated; cannot confirm Modal outage"
        )
        return False
    except ModalBackendUnavailable:
        return True


def _log_modal_status_after_threshold(
    channel: str,
    *,
    circuits: CircuitRegistry,
    check_modal_status: Callable[[], dict[str, Any]],
) -> None:
    if not circuits.should_check_modal_status(channel):
        return
    circuits.record_modal_status_check(channel)
    try:
        LOGGER.warning(
            "Modal failover threshold reached; status page snapshot: %s",
            modal_status_summary(check_modal_status()),
        )
    except Exception:
        LOGGER.warning("Modal status page check failed", exc_info=True)


def modal_status_summary(status: dict[str, Any]) -> dict[str, Any]:
    attributes = status.get("data", {}).get("attributes", {})
    summary: dict[str, Any] = {
        "aggregate_state": attributes.get("aggregate_state"),
        "resources": {},
    }
    relevant_names = {"CPU functions", "Web endpoints"}
    for included in status.get("included", []):
        if included.get("type") != "status_page_resource":
            continue
        resource = included.get("attributes", {})
        name = resource.get("public_name")
        if name not in relevant_names:
            continue
        summary["resources"][name] = resource.get("status")
    return summary


def _backend_unavailable_response(
    resolved: ResolvedFailoverChannel,
) -> Response:
    response = jsonify(
        {
            "status": "error",
            "code": "backend_unavailable",
            "message": (
                "No healthy household API backend is currently available."
            ),
            "route_channel": resolved.channel,
            "primary_backend": "modal",
            "fallback_backend": "cloud_run",
            "retry_after_seconds": RETRY_AFTER_SECONDS,
        }
    )
    response.status_code = 503
    response.headers["Retry-After"] = str(RETRY_AFTER_SECONDS)
    return response


def _gateway_unavailable_response(message: str) -> Response:
    response = jsonify(
        {
            "status": "error",
            "code": "gateway_unavailable",
            "message": message,
            "retry_after_seconds": RETRY_AFTER_SECONDS,
        }
    )
    response.status_code = 503
    response.headers["Retry-After"] = str(RETRY_AFTER_SECONDS)
    return response


def _with_gateway_headers(
    response: Response,
    *,
    backend: str,
    primary_state: str,
    channel: str,
) -> Response:
    response.headers["X-PolicyEngine-Backend"] = backend
    response.headers["X-PolicyEngine-Primary-Backend"] = "modal"
    response.headers["X-PolicyEngine-Primary-State"] = primary_state
    response.headers["X-PolicyEngine-Route-Channel"] = channel
    return response


def _cloud_run_auth_header(audience: str) -> dict[str, str]:
    if os.getenv("HOUSEHOLD_FAILOVER_DISABLE_CLOUD_RUN_AUTH"):
        return {}
    token = id_token.fetch_id_token(GoogleAuthRequest(), audience)
    return {"Authorization": f"Bearer {token}"}


def _run_modal_operation(
    operation: Callable[[], Any],
    *,
    timeout_seconds: float,
    executor: concurrent.futures.ThreadPoolExecutor | None = None,
    semaphore: threading.BoundedSemaphore | None = None,
    monitor: _ExecutorMonitor | None = None,
) -> Any:
    target_executor = _MODAL_EXECUTOR if executor is None else executor
    target_semaphore = (
        _MODAL_EXECUTOR_SEMAPHORE if semaphore is None else semaphore
    )
    if monitor is not None:
        acquired = monitor.try_acquire(target_semaphore)
    else:
        acquired = target_semaphore.acquire(blocking=False)
    if not acquired:
        raise ModalExecutorSaturated("Modal operation executor is saturated")

    try:
        context = copy_context()
        future = target_executor.submit(context.run, operation)
    except Exception:
        if monitor is not None:
            monitor.release(target_semaphore, saturated=False)
        else:
            target_semaphore.release()
        raise

    def _release_permit(done_future: concurrent.futures.Future[Any]) -> None:
        if monitor is not None:
            saturated = False
            if not done_future.cancelled():
                try:
                    saturated = isinstance(
                        done_future.exception(), ModalExecutorSaturated
                    )
                except BaseException:
                    saturated = False
            monitor.release(target_semaphore, saturated=saturated)
        else:
            target_semaphore.release()

    future.add_done_callback(_release_permit)
    done, _ = concurrent.futures.wait([future], timeout=timeout_seconds)
    if not done:
        future.cancel()
        raise ModalBackendUnavailable(
            f"Modal operation timed out after {timeout_seconds:g}s"
        )
    try:
        return future.result()
    except ModalExecutorSaturated:
        if monitor is not None:
            monitor.record_injected_saturation()
        raise
    except ModalBackendUnavailable:
        raise
    except Exception as exc:
        raise ModalBackendUnavailable(str(exc)) from exc


def _run_modal_probe(
    operation: Callable[[], Any],
    *,
    timeout_seconds: float,
    monitor: _ExecutorMonitor | None = None,
) -> Any:
    """Run a health probe / canary check on the dedicated probe executor."""
    return _run_modal_operation(
        operation,
        timeout_seconds=timeout_seconds,
        executor=_MODAL_PROBE_EXECUTOR,
        semaphore=_MODAL_PROBE_EXECUTOR_SEMAPHORE,
        monitor=monitor,
    )


def _modal_operation_timeout_seconds(
    env_var: str,
    default: float,
    *,
    legacy_timeout_seconds: float | None = None,
) -> float:
    if legacy_timeout_seconds is not None:
        return _positive_finite_float(
            legacy_timeout_seconds, "modal_timeout_seconds"
        )
    raw_value = os.getenv(env_var, "") or os.getenv(
        "HOUSEHOLD_FAILOVER_MODAL_TIMEOUT_SECONDS",
        "",
    )
    return _operation_timeout_seconds_from_value(raw_value, default)


def modal_circuit_policy_from_env() -> ModalCircuitPolicy:
    return ModalCircuitPolicy(
        failure_min_count=_operation_int_from_env(
            "HOUSEHOLD_FAILOVER_MODAL_FAILURE_MIN_COUNT",
            MODAL_FAILURE_MIN_COUNT,
            minimum=1,
        ),
        unconfirmed_failure_min_count=_operation_int_from_env(
            "HOUSEHOLD_FAILOVER_MODAL_UNCONFIRMED_FAILURE_MIN_COUNT",
            MODAL_UNCONFIRMED_FAILURE_MIN_COUNT,
            minimum=1,
        ),
        unconfirmed_failure_window_seconds=_operation_timeout_seconds(
            "HOUSEHOLD_FAILOVER_MODAL_UNCONFIRMED_FAILURE_WINDOW_SECONDS",
            MODAL_UNCONFIRMED_FAILURE_WINDOW_SECONDS,
        ),
        sustained_failure_seconds=_operation_timeout_seconds(
            "HOUSEHOLD_FAILOVER_MODAL_SUSTAINED_FAILURE_SECONDS",
            MODAL_SUSTAINED_FAILURE_SECONDS,
        ),
        sustained_failure_min_count=_operation_int_from_env(
            "HOUSEHOLD_FAILOVER_MODAL_SUSTAINED_FAILURE_MIN_COUNT",
            MODAL_SUSTAINED_FAILURE_MIN_COUNT,
            minimum=1,
        ),
        failure_rate=min(
            1.0,
            _operation_timeout_seconds(
                "HOUSEHOLD_FAILOVER_MODAL_FAILURE_RATE",
                MODAL_FAILURE_RATE,
            ),
        ),
        failure_window_seconds=_operation_timeout_seconds(
            "HOUSEHOLD_FAILOVER_MODAL_FAILURE_WINDOW_SECONDS",
            MODAL_FAILURE_WINDOW_SECONDS,
        ),
        min_open_seconds=_operation_timeout_seconds(
            "HOUSEHOLD_FAILOVER_MODAL_MIN_OPEN_SECONDS",
            MODAL_MIN_OPEN_SECONDS,
        ),
        recovery_successes=_operation_int_from_env(
            "HOUSEHOLD_FAILOVER_MODAL_RECOVERY_SUCCESSES",
            MODAL_RECOVERY_SUCCESSES,
            minimum=1,
        ),
    )


def _positive_finite_float(value: float, name: str) -> float:
    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite")
    return max(value, 0.001)


def _operation_int_from_env(
    env_var: str,
    default: int,
    *,
    minimum: int,
) -> int:
    raw_value = os.getenv(env_var, "")
    if not raw_value:
        return default
    try:
        value = int(raw_value)
    except ValueError:
        return default
    return max(value, minimum)


def _operation_timeout_seconds(env_var: str, default: float) -> float:
    return _operation_timeout_seconds_from_value(
        os.getenv(env_var, ""),
        default,
    )


def _operation_timeout_seconds_from_value(
    raw_value: str,
    default: float,
) -> float:
    if not raw_value:
        return default
    try:
        timeout = float(raw_value)
    except ValueError:
        return default
    if not math.isfinite(timeout):
        return default
    return max(timeout, 0.001)


def _modal_lookup(
    lookup: Callable[..., Any],
    app_name: str,
    object_name: str,
) -> Any:
    environment = os.getenv(MODAL_ENVIRONMENT_ENV, "").strip()
    if environment:
        return lookup(
            app_name,
            object_name,
            environment_name=environment,
        )
    return lookup(app_name, object_name)


def _join_url(base_url: str, path: str) -> str:
    return f"{base_url.rstrip('/')}/{path.lstrip('/')}"
