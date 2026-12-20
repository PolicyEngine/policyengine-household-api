from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
import concurrent.futures
import os
import threading
import time
from typing import Any, NotRequired, TypedDict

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


def _default_cancellation_grace_seconds(timeout_seconds: float) -> float:
    return min(
        MODAL_CANCELLATION_GRACE_SECONDS,
        max(MODAL_MIN_CANCELLATION_GRACE_SECONDS, timeout_seconds * 0.1),
    )


class _ModalAsyncRunner:
    """Run timed Modal calls on one lazily created process-local event loop.

    Cooperative ``asyncio.timeout()`` cancels a hung Modal coroutine, but
    Modal's synchronicity bridge awaits underlying cancellation cleanup. If the
    Modal transport or synchronization loop is wedged and resists cancellation,
    the caller thread must still unblock after a bounded grace period so the
    gateway's executor threads and semaphore permits cannot leak permanently.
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
        self._owner_pid: int | None = None
        self._abandoned_lock = threading.Lock()
        self._active_abandoned_count = 0
        self._abandoned_since: float | None = None

    def run(
        self,
        coroutine: Coroutine[Any, Any, Any],
        *,
        timeout_seconds: float,
        cancellation_grace_seconds: float | None = None,
    ) -> Any:
        grace = (
            _default_cancellation_grace_seconds(timeout_seconds)
            if cancellation_grace_seconds is None
            else max(cancellation_grace_seconds, 0.0)
        )
        hard_timeout = timeout_seconds + grace
        loop = self._get_loop()
        result_future: concurrent.futures.Future[Any] = (
            concurrent.futures.Future()
        )
        state_lock = threading.Lock()
        abandoned = False
        task_done = False
        task_ref: asyncio.Task[Any] | None = None

        def _on_task_done(done_task: asyncio.Task[Any]) -> None:
            nonlocal task_done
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
            with state_lock:
                if task_done:
                    return
                task_done = True
                was_abandoned = abandoned
            if was_abandoned:
                self._record_abandoned_finish()

        def _start_on_loop() -> None:
            nonlocal task_done, task_ref
            with state_lock:
                if abandoned:
                    task_done = True
                    coroutine.close()
                    should_finish = True
                else:
                    should_finish = False
            if should_finish:
                self._record_abandoned_finish()
                return
            task = loop.create_task(coroutine)
            task.add_done_callback(_on_task_done)
            with state_lock:
                task_ref = task
                cancel_now = abandoned
            if cancel_now:
                task.cancel()

        try:
            loop.call_soon_threadsafe(_start_on_loop)
        except BaseException:
            coroutine.close()
            raise
        try:
            return result_future.result(timeout=hard_timeout)
        except concurrent.futures.TimeoutError as exc:
            with state_lock:
                if not task_done:
                    abandoned = True
                    self._record_abandoned_start()
                task_to_cancel = task_ref
            if task_to_cancel is not None:
                try:
                    loop.call_soon_threadsafe(task_to_cancel.cancel)
                except RuntimeError:
                    pass
            raise TimeoutError(
                f"Modal call did not unwind within {hard_timeout:g}s"
            ) from exc

    def abandoned_call_count(self) -> int:
        with self._abandoned_lock:
            return self._active_abandoned_count

    def abandoned_duration(self) -> float:
        with self._abandoned_lock:
            if self._abandoned_since is None:
                return 0.0
            return max(0.0, self._time() - self._abandoned_since)

    def _record_abandoned_start(self) -> None:
        with self._abandoned_lock:
            if self._active_abandoned_count == 0:
                self._abandoned_since = self._time()
            self._active_abandoned_count += 1

    def _record_abandoned_finish(self) -> None:
        with self._abandoned_lock:
            self._active_abandoned_count = max(
                0, self._active_abandoned_count - 1
            )
            if self._active_abandoned_count == 0:
                self._abandoned_since = None

    def _get_loop(self) -> asyncio.AbstractEventLoop:
        current_pid = os.getpid()
        with self._lock:
            if (
                self._owner_pid == current_pid
                and self._thread is not None
                and self._thread.is_alive()
                and self._loop is not None
            ):
                return self._loop

            loop = asyncio.new_event_loop()
            started = threading.Event()

            def run_loop() -> None:
                asyncio.set_event_loop(loop)
                started.set()
                loop.run_forever()

            thread = threading.Thread(
                target=run_loop,
                name="household-modal-async",
                daemon=True,
            )
            self._loop = loop
            self._thread = thread
            self._owner_pid = current_pid
            with self._abandoned_lock:
                self._active_abandoned_count = 0
                self._abandoned_since = None
            thread.start()
            started.wait()
            return loop


_MODAL_ASYNC_RUNNER = _ModalAsyncRunner()


def modal_async_abandoned_duration() -> float:
    """Return how long unfinished abandoned Modal async calls have persisted."""
    return _MODAL_ASYNC_RUNNER.abandoned_duration()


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

    lookup_kwargs: dict[str, Any] = {}
    if environment_name:
        lookup_kwargs["environment_name"] = environment_name
    deadline = (
        time.monotonic() + timeout_seconds
        if timeout_seconds is not None
        else None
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
        remaining = (
            deadline - time.monotonic() if deadline is not None else None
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
    a hard synchronous ``future.result()`` deadline so a hung control-plane
    connection or cancellation-resistant synchronicity bridge cannot block
    the calling thread indefinitely.
    """
    if timeout_seconds is None:
        return function.remote(*args, **kwargs)
    if timeout_seconds <= 0:
        raise TimeoutError(f"Modal call timed out after {timeout_seconds:g}s")
    return _MODAL_ASYNC_RUNNER.run(
        _call_modal_function_with_timeout(
            function,
            args,
            kwargs,
            timeout_seconds,
        ),
        timeout_seconds=timeout_seconds,
        cancellation_grace_seconds=cancellation_grace_seconds,
    )


async def _call_modal_function_with_timeout(
    function: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    timeout_seconds: float,
) -> Any:
    async with asyncio.timeout(timeout_seconds):
        return await function.remote.aio(*args, **kwargs)
