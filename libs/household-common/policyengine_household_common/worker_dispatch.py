from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
import concurrent.futures
import math
import os
import threading
import time
from typing import Any, NotRequired, TypedDict
import weakref

from policyengine_household_common.observability.segments import SegmentName
from policyengine_household_common.routing_metadata import (
    routing_environ_overrides,
)
from policyengine_observability import segment


# Set by the public Cloud Run gateway on every request it forwards, after it
# has applied its per-caller rate limits. Requests without it (for example
# from a gateway deployed before those limits existed) keep the household
# app's own limits.
GATEWAY_RATE_LIMITED_PAYLOAD_KEY = "gateway_rate_limited"
# WSGI environ key set when a replayed request carries that marker. HTTP
# clients cannot set it: request headers reach the environ only as ``HTTP_*``
# keys.
GATEWAY_RATE_LIMITED_ENVIRON_KEY = "policyengine.gateway_rate_limited"

HOP_BY_HOP_RESPONSE_HEADERS = {
    "connection",
    "content-encoding",
    "content-length",
    "transfer-encoding",
}

# Bounded grace after ``asyncio.timeout`` fires so cooperative cancellation
# (including Modal's synchronicity bridge) can clean up before the caller
# abandons the task and unblocks its executor thread.
MODAL_CANCELLATION_GRACE_SECONDS = 1.0
MODAL_MIN_CANCELLATION_GRACE_SECONDS = 0.02
_monotonic = time.monotonic


def default_cancellation_grace_seconds(timeout_seconds: float) -> float:
    return min(
        MODAL_CANCELLATION_GRACE_SECONDS,
        max(MODAL_MIN_CANCELLATION_GRACE_SECONDS, timeout_seconds * 0.1),
    )


class _ModalAsyncRunner:
    """Run timed Modal calls on one lazily created process-local event loop.

    Cooperative ``asyncio.timeout()`` cancels a hung Modal coroutine, but
    Modal's synchronicity bridge awaits underlying SDK cancellation cleanup.
    If the Modal transport or synchronization loop is wedged and resists
    cancellation, the caller thread must still unblock after a bounded grace
    period so the gateway's executor threads and semaphore permits cannot leak
    permanently.

    When the caller unblocks at ``timeout + grace``, the runner intentionally
    does NOT send a second ``task.cancel()`` to an already-started task:
    ``asyncio.timeout()`` already initiated cancellation, and a second
    cancellation would interrupt Modal's synchronicity cleanup wait and hide
    still-stuck SDK work. Instead, the runner keeps a strong reference to each
    abandoned task with its own abandonment timestamp until the underlying
    work genuinely finishes.
    """

    def __init__(
        self,
        *,
        time_source: Callable[[], float] | None = None,
    ) -> None:
        self._time = time_source or time.monotonic
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._owner_pid: int = os.getpid()
        self._abandoned_lock = threading.Lock()
        self._abandoned_entries: dict[object, float] = {}
        self._abandoned_listeners: list[weakref.ref[Callable[[], None]]] = []
        self._strong_tasks: set[asyncio.Task[Any]] = set()
        if hasattr(os, "register_at_fork"):
            runner_ref = weakref.ref(self)

            def _after_fork() -> None:
                runner = runner_ref()
                if runner is not None:
                    runner._reset_after_fork()

            os.register_at_fork(after_in_child=_after_fork)

    def _reset_after_fork(self) -> None:
        self._lock = threading.Lock()
        self._loop = None
        self._thread = None
        self._owner_pid = os.getpid()
        self._abandoned_lock = threading.Lock()
        self._abandoned_entries = {}
        self._strong_tasks = set()

    def add_abandoned_listener(self, callback: Callable[[], None]) -> None:
        """Register a weak listener invoked when abandonment state changes."""
        ref = (
            weakref.WeakMethod(callback)
            if hasattr(callback, "__self__")
            else weakref.ref(callback)
        )
        with self._abandoned_lock:
            self._abandoned_listeners = [
                existing
                for existing in self._abandoned_listeners
                if existing() is not None
            ]
            self._abandoned_listeners.append(ref)

    def _notify_abandoned_listeners(self) -> None:
        with self._abandoned_lock:
            callbacks: list[Callable[[], None]] = []
            live: list[weakref.ref[Callable[[], None]]] = []
            for ref in self._abandoned_listeners:
                cb = ref()
                if cb is not None:
                    live.append(ref)
                    callbacks.append(cb)
            self._abandoned_listeners = live
        for cb in callbacks:
            try:
                cb()
            except Exception:
                pass

    def close(self, *, timeout_seconds: float = 2.0) -> None:
        """Stop the background event-loop thread cleanly (primarily for tests)."""
        with self._lock:
            loop = self._loop
            thread = self._thread
            self._loop = None
            self._thread = None
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout_seconds)
        if loop is not None and not loop.is_closed() and not loop.is_running():
            loop.close()

    def run(
        self,
        coroutine: Coroutine[Any, Any, Any],
        *,
        timeout_seconds: float,
        cancellation_grace_seconds: float | None = None,
    ) -> Any:
        grace = (
            default_cancellation_grace_seconds(timeout_seconds)
            if cancellation_grace_seconds is None
            else max(cancellation_grace_seconds, 0.0)
        )
        hard_timeout = timeout_seconds + grace
        started_monotonic = time.monotonic()
        soft_deadline = started_monotonic + timeout_seconds
        hard_deadline = started_monotonic + hard_timeout

        try:
            loop = self._get_loop(deadline=hard_deadline)
        except BaseException:
            coroutine.close()
            raise

        result_future: concurrent.futures.Future[Any] = (
            concurrent.futures.Future()
        )
        done_event = threading.Event()
        state_lock = threading.Lock()
        abandoned = False
        task_done = False
        token = object()

        async def _run_with_timeout() -> Any:
            with state_lock:
                already_abandoned = abandoned
            if already_abandoned:
                coroutine.close()
                raise TimeoutError(
                    f"Modal call timed out before starting ({timeout_seconds:g}s)"
                )
            remaining_soft = soft_deadline - time.monotonic()
            if remaining_soft <= 0:
                coroutine.close()
                raise TimeoutError(
                    f"Modal call timed out after {timeout_seconds:g}s"
                )
            async with asyncio.timeout(remaining_soft):
                return await coroutine

        def _on_task_done(done_task: asyncio.Task[Any]) -> None:
            nonlocal task_done
            self._strong_tasks.discard(done_task)
            if not result_future.done():
                if done_task.cancelled():
                    result_future.cancel()
                else:
                    exc = done_task.exception()
                    if exc is not None:
                        result_future.set_exception(exc)
                    else:
                        result_future.set_result(done_task.result())
            elif not done_task.cancelled():
                # Consume any exception on an abandoned task so asyncio does
                # not log "Task exception was never retrieved".
                try:
                    done_task.exception()
                except BaseException:
                    pass
            done_event.set()
            with state_lock:
                if task_done:
                    return
                task_done = True
                was_abandoned = abandoned
            if was_abandoned:
                self._record_abandoned_finish(token)

        def _start_on_loop() -> None:
            nonlocal task_done
            with state_lock:
                if abandoned:
                    task_done = True
                    coroutine.close()
                    should_finish = True
                else:
                    should_finish = False
            if should_finish:
                done_event.set()
                self._record_abandoned_finish(token)
                return
            task = loop.create_task(_run_with_timeout())
            self._strong_tasks.add(task)
            task.add_done_callback(_on_task_done)

        try:
            loop.call_soon_threadsafe(_start_on_loop)
        except BaseException:
            coroutine.close()
            raise

        remaining_hard = max(0.0, hard_deadline - time.monotonic())
        if not done_event.wait(timeout=remaining_hard):
            with state_lock:
                if not task_done:
                    abandoned = True
                    self._record_abandoned_start(token)
                    still_running = True
                else:
                    still_running = False
            if still_running:
                raise TimeoutError(
                    f"Modal call did not unwind within {hard_timeout:g}s"
                )

        # Wait completed (not a hard-deadline abandonment): propagate the
        # coroutine's own result or exception (including cooperative
        # TimeoutError) without misclassifying it as an abandoned hang.
        return result_future.result()

    def abandoned_call_count(self) -> int:
        with self._abandoned_lock:
            return len(self._abandoned_entries)

    def abandoned_elapsed(self) -> float | None:
        with self._abandoned_lock:
            if not self._abandoned_entries:
                return None
            oldest = min(self._abandoned_entries.values())
            return max(0.0, self._time() - oldest)

    def abandoned_duration(self) -> float:
        elapsed = self.abandoned_elapsed()
        return 0.0 if elapsed is None else elapsed

    def _record_abandoned_start(self, token: object) -> None:
        with self._abandoned_lock:
            self._abandoned_entries[token] = self._time()
        self._notify_abandoned_listeners()

    def _record_abandoned_finish(self, token: object) -> None:
        with self._abandoned_lock:
            removed = self._abandoned_entries.pop(token, None) is not None
        if removed:
            self._notify_abandoned_listeners()

    def _get_loop(self, *, deadline: float) -> asyncio.AbstractEventLoop:
        current_pid = os.getpid()
        with self._lock:
            if (
                self._owner_pid == current_pid
                and self._thread is not None
                and self._thread.is_alive()
                and self._loop is not None
                and not self._loop.is_closed()
            ):
                return self._loop

            started = threading.Event()
            init_aborted = threading.Event()
            startup_error: list[BaseException] = []
            created_loop: list[asyncio.AbstractEventLoop] = []

            def run_loop() -> None:
                loop: asyncio.AbstractEventLoop | None = None
                try:
                    loop = asyncio.new_event_loop()
                    asyncio.set_event_loop(loop)
                    created_loop.append(loop)
                except BaseException as exc:
                    startup_error.append(exc)
                    started.set()
                    return
                started.set()
                if init_aborted.is_set():
                    loop.close()
                    return
                loop.run_forever()

            thread = threading.Thread(
                target=run_loop,
                name="household-modal-async",
                daemon=True,
            )
            thread.start()
            remaining = max(0.0, deadline - time.monotonic())
            if not started.wait(timeout=remaining):
                init_aborted.set()
                raise TimeoutError(
                    "Modal async event loop did not start before deadline"
                )
            if startup_error:
                raise startup_error[0]
            loop = created_loop[0]
            self._loop = loop
            self._thread = thread
            self._owner_pid = current_pid
            with self._abandoned_lock:
                self._abandoned_entries.clear()
            self._strong_tasks.clear()
            return loop


_MODAL_ASYNC_RUNNER = _ModalAsyncRunner()


def modal_async_abandoned_elapsed() -> float | None:
    """Return elapsed seconds of oldest unfinished abandoned call, or None."""
    return _MODAL_ASYNC_RUNNER.abandoned_elapsed()


def modal_async_abandoned_duration() -> float:
    """Return how long unfinished abandoned Modal async calls have persisted."""
    return _MODAL_ASYNC_RUNNER.abandoned_duration()


def register_modal_abandonment_listener(
    callback: Callable[[], None],
) -> None:
    """Register a weak callback fired when Modal async abandonment changes."""
    _MODAL_ASYNC_RUNNER.add_abandoned_listener(callback)


class WorkerRequest(TypedDict):
    """Serializable HTTP request accepted by a calculation worker."""

    method: str
    path: str
    query_string: str
    headers: dict[str, str]
    body: bytes
    modal_routing: NotRequired[dict[str, str] | None]
    gateway_rate_limited: NotRequired[bool]


class WorkerResult(TypedDict):
    """HTTP response returned by a calculation worker."""

    status_code: int
    body: NotRequired[bytes | str | None]
    headers: NotRequired[list[tuple[str, str]]]


def dispatch_to_flask_app(flask_app, payload: WorkerRequest) -> WorkerResult:
    path = _path_with_query(
        str(payload.get("path") or ""),
        str(payload.get("query_string") or ""),
    )
    method = str(payload.get("method") or "GET")
    body = payload.get("body")
    headers = dict(payload.get("headers") or {})
    environ_overrides: dict[str, Any] = dict(
        routing_environ_overrides(payload)
    )
    if payload.get(GATEWAY_RATE_LIMITED_PAYLOAD_KEY) is True:
        environ_overrides[GATEWAY_RATE_LIMITED_ENVIRON_KEY] = True

    response = flask_app.test_client().open(
        path=path,
        method=method,
        data=body if method != "GET" else None,
        headers=headers,
        environ_overrides=environ_overrides,
    )

    return {
        "status_code": response.status_code,
        "body": response.get_data(),
        "headers": [
            (key, value)
            for key, value in response.headers.items()
            if key.lower() not in HOP_BY_HOP_RESPONSE_HEADERS
        ],
    }


def _path_with_query(path: str, query_string: str) -> str:
    normalized_path = "/" + path.lstrip("/")
    if query_string:
        return f"{normalized_path}?{query_string}"
    return normalized_path


def call_modal_worker_dispatch(
    app_name: str,
    payload: WorkerRequest,
    *,
    environment_name: str | None = None,
    timeout_seconds: float | None = None,
) -> WorkerResult:
    """Dispatch a request payload to a deployed Modal worker app.

    Prefer the class-based worker (post #1528). During a release transition
    the existing frontier is promoted to current without a redeploy, so for
    one release cycle the current worker may still expose the pre-#1528
    top-level ``handle_household_request`` function; fall back to that shape
    when the class is not present.

    ``timeout_seconds`` bounds lookup hydration, control-plane dispatch, and
    the wait for the dispatch result; without it Modal waits indefinitely,
    including for an input queued behind a container that never finishes
    booting.
    """
    import modal

    if timeout_seconds is not None and not math.isfinite(timeout_seconds):
        raise ValueError("timeout_seconds must be finite")
    lookup_kwargs: dict[str, Any] = {}
    if environment_name:
        lookup_kwargs["environment_name"] = environment_name
    deadline = (
        _monotonic() + timeout_seconds if timeout_seconds is not None else None
    )

    try:
        with segment(SegmentName.MODAL_WORKER_LOOKUP, backend="modal"):
            worker_cls = modal.Cls.from_name(
                app_name,
                "HouseholdWorker",
                **lookup_kwargs,
            )
        with segment(SegmentName.MODAL_REMOTE_EXECUTION, backend="modal"):
            return _dispatch_result(
                worker_cls().handle_household_request,
                payload,
                timeout_seconds,
            )
    except modal.exception.NotFoundError:
        remaining = deadline - _monotonic() if deadline is not None else None
        if remaining is not None and remaining <= 0:
            raise TimeoutError(
                f"Modal call timed out after {timeout_seconds:g}s"
            )
        with segment(SegmentName.MODAL_WORKER_LOOKUP, backend="modal"):
            worker_function = modal.Function.from_name(
                app_name,
                "handle_household_request",
                **lookup_kwargs,
            )
        with segment(SegmentName.MODAL_REMOTE_EXECUTION, backend="modal"):
            return _dispatch_result(
                worker_function,
                payload,
                remaining,
            )


def _dispatch_result(
    method: Any,
    payload: WorkerRequest,
    timeout_seconds: float | None,
) -> WorkerResult:
    return call_modal_function(
        method,
        payload,
        timeout_seconds=timeout_seconds,
    )


def call_modal_function(
    function: Any,
    *args: Any,
    timeout_seconds: float | None = None,
    cancellation_grace_seconds: float | None = None,
    **kwargs: Any,
) -> Any:
    """Invoke a Modal function using canonical ``remote`` with an optional deadline.

    When ``timeout_seconds`` is set, runs Modal's canonical ``remote.aio()``
    inside ``asyncio.timeout()`` on the process-local async runner, backed by
    a hard synchronous wait deadline so a hung control-plane connection or
    cancellation-resistant synchronicity bridge cannot block the calling
    thread indefinitely.
    """
    if timeout_seconds is None:
        return function.remote(*args, **kwargs)
    if not math.isfinite(timeout_seconds):
        raise ValueError("timeout_seconds must be finite")
    if timeout_seconds <= 0:
        raise TimeoutError(f"Modal call timed out after {timeout_seconds:g}s")
    return _MODAL_ASYNC_RUNNER.run(
        _call_modal_function_async(function, args, kwargs),
        timeout_seconds=timeout_seconds,
        cancellation_grace_seconds=cancellation_grace_seconds,
    )


async def _call_modal_function_async(
    function: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    return await function.remote.aio(*args, **kwargs)
