from __future__ import annotations

import asyncio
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

    ``timeout_seconds`` bounds the dispatch and the wait for its result
    (see ``call_with_deadline``), for both shapes together; without it
    Modal waits indefinitely, including for an input queued behind a
    container that never finishes booting.
    """
    import modal

    started = time.monotonic()
    lookup_kwargs: dict[str, Any] = {}
    if environment_name:
        lookup_kwargs["environment_name"] = environment_name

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
        with segment(SegmentName.MODAL_WORKER_LOOKUP, backend="modal"):
            worker_function = modal.Function.from_name(
                app_name,
                "handle_household_request",
                **lookup_kwargs,
            )
        if timeout_seconds is not None:
            timeout_seconds -= time.monotonic() - started
        with segment(SegmentName.MODAL_REMOTE_EXECUTION, backend="modal"):
            return _dispatch_result(
                worker_function,
                payload,
                timeout_seconds,
            )


def _dispatch_result(
    method: Any,
    payload: WorkerRequest,
    timeout_seconds: float | None,
) -> WorkerResult:
    if timeout_seconds is None:
        return method.remote(payload)
    return call_with_deadline(method, payload, timeout_seconds=timeout_seconds)


def call_with_deadline(
    function: Any, *args: Any, timeout_seconds: float
) -> Any:
    """Call a Modal function and stop waiting after ``timeout_seconds``.

    ``function.spawn(...).get(timeout=...)`` is not enough: ``spawn`` itself
    waits for Modal's servers, with no limit. Cancelling the async version
    ends the wait at either step, so the calling thread is free again. A call
    that has already reached Modal may go on running there.
    """

    async def call() -> Any:
        async with asyncio.timeout(timeout_seconds):
            handle = await function.spawn.aio(*args)
            return await handle.get.aio(timeout=timeout_seconds)

    return asyncio.run(call())
