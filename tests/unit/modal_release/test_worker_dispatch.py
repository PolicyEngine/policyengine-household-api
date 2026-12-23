import asyncio
import gc
import threading
import time

from flask import Flask, Response, request
import modal
import pytest
import synchronicity

from policyengine_household_common import worker_dispatch
from policyengine_household_common.worker_dispatch import (
    _ModalAsyncRunner,
    call_modal_function,
    call_modal_worker_dispatch,
    dispatch_to_flask_app,
)
from policyengine_household_common.routing_metadata import (
    MODAL_ROUTING_PAYLOAD_KEY,
    REQUESTED_VERSION_ENVIRON_KEY,
    RESOLVED_CHANNEL_ENVIRON_KEY,
)
from tests.fixtures.modal_fakes import (
    FakeModalNotFoundError,
    FakeWorkerDispatch,
    install_fake_modal,
)


def test_dispatch_to_flask_app_preserves_request_shape():
    app = Flask(__name__)

    @app.post("/us/calculate")
    def calculate():
        return {
            "auth": request.headers["Authorization"],
            "query": request.args["trace"],
            "body": request.get_json(),
        }

    response = dispatch_to_flask_app(
        app,
        {
            "method": "POST",
            "path": "us/calculate",
            "query_string": "trace=true",
            "headers": {
                "Authorization": "Bearer token",
                "Content-Type": "application/json",
            },
            "body": b'{"household": {}}',
        },
    )

    assert response["status_code"] == 200
    assert b'"auth":"Bearer token"' in response["body"]
    assert b'"query":"true"' in response["body"]
    assert b'"body":{"household":{}}' in response["body"]


def test_dispatch_to_flask_app_sets_modal_routing_environ():
    app = Flask(__name__)

    @app.post("/us/calculate")
    def calculate():
        return {
            "requested_version": request.environ[
                REQUESTED_VERSION_ENVIRON_KEY
            ],
            "resolved_channel": request.environ[RESOLVED_CHANNEL_ENVIRON_KEY],
        }

    response = dispatch_to_flask_app(
        app,
        {
            "method": "POST",
            "path": "us/calculate",
            "query_string": "",
            "headers": {"Content-Type": "application/json"},
            "body": b'{"household": {}}',
            MODAL_ROUTING_PAYLOAD_KEY: {
                "requested_version": "1.691.1",
                "resolved_channel": "frontier",
            },
        },
    )

    assert response["status_code"] == 200
    assert b'"requested_version":"1.691.1"' in response["body"]
    assert b'"resolved_channel":"frontier"' in response["body"]


def test_dispatch_to_flask_app_ignores_invalid_modal_routing_payload():
    app = Flask(__name__)

    @app.post("/us/calculate")
    def calculate():
        return {
            "requested_version_present": (
                REQUESTED_VERSION_ENVIRON_KEY in request.environ
            ),
            "resolved_channel_present": (
                RESOLVED_CHANNEL_ENVIRON_KEY in request.environ
            ),
        }

    response = dispatch_to_flask_app(
        app,
        {
            "method": "POST",
            "path": "us/calculate",
            "query_string": "",
            "headers": {"Content-Type": "application/json"},
            "body": b'{"household": {}}',
            MODAL_ROUTING_PAYLOAD_KEY: {
                "requested_version": "frontier",
                "resolved_channel": "stable",
            },
        },
    )

    assert response["status_code"] == 200
    assert b'"requested_version_present":false' in response["body"]
    assert b'"resolved_channel_present":false' in response["body"]


def test_dispatch_to_flask_app_removes_hop_by_hop_response_headers():
    app = Flask(__name__)

    @app.get("/liveness_check")
    def liveness_check():
        return Response(
            "OK",
            headers={
                "Connection": "close",
                "Content-Length": "2",
                "X-Diagnostic": "kept",
            },
        )

    response = dispatch_to_flask_app(
        app,
        {
            "method": "GET",
            "path": "/liveness_check",
            "query_string": "",
            "headers": {},
            "body": b"",
        },
    )

    response_headers = dict(response["headers"])
    assert "Connection" not in response_headers
    assert "Content-Length" not in response_headers
    assert response_headers["X-Diagnostic"] == "kept"


def test_call_modal_worker_dispatch_uses_worker_class(monkeypatch):
    captured = {}
    payload = {
        "method": "POST",
        "path": "/us/calculate",
        "query_string": "",
        "headers": {"Content-Type": "application/json"},
        "body": b'{"household":{"foo":"bar"}}',
    }

    class StubMethod:
        def remote(self, payload):
            captured["payload"] = payload
            return {"status_code": 200, "body": b'{"status":"ok"}'}

    class StubInstance:
        handle_household_request = StubMethod()

    class StubClass:
        def __call__(self):
            return StubInstance()

    def fake_cls_from_name(app_name, class_name):
        captured["app_name"] = app_name
        captured["class_name"] = class_name
        return StubClass()

    monkeypatch.setattr(
        modal.Cls, "from_name", staticmethod(fake_cls_from_name)
    )
    monkeypatch.setattr(
        modal.Function,
        "from_name",
        staticmethod(
            lambda *_args: (_ for _ in ()).throw(
                AssertionError("legacy function lookup must not run")
            )
        ),
    )

    result = call_modal_worker_dispatch("frontier-app", payload)

    assert result["status_code"] == 200
    assert captured == {
        "app_name": "frontier-app",
        "class_name": "HouseholdWorker",
        "payload": payload,
    }


def test_call_modal_worker_dispatch_supports_legacy_function(monkeypatch):
    captured = {}
    payload = {
        "method": "POST",
        "path": "/us/calculate",
        "query_string": "",
        "headers": {"Content-Type": "application/json"},
        "body": b'{"household":{"foo":"bar"}}',
    }

    def fake_cls_from_name(app_name, class_name):
        raise modal.exception.NotFoundError(
            f"No class named `{class_name}` in app `{app_name}`"
        )

    class StubFunction:
        def remote(self, payload):
            captured["payload"] = payload
            return {"status_code": 200, "body": b'{"status":"ok"}'}

    def fake_function_from_name(app_name, function_name):
        captured["app_name"] = app_name
        captured["function_name"] = function_name
        return StubFunction()

    monkeypatch.setattr(
        modal.Cls, "from_name", staticmethod(fake_cls_from_name)
    )
    monkeypatch.setattr(
        modal.Function, "from_name", staticmethod(fake_function_from_name)
    )

    result = call_modal_worker_dispatch("current-app", payload)

    assert result["status_code"] == 200
    assert captured == {
        "app_name": "current-app",
        "function_name": "handle_household_request",
        "payload": payload,
    }


def test_call_modal_worker_dispatch_uses_canonical_remote_aio_when_timed(
    monkeypatch,
):
    worker = FakeWorkerDispatch(
        results=[{"status_code": 200, "body": b"OK", "headers": []}],
        expected_app_name="frontier-app",
        expected_environment_name="testing",
    )
    install_fake_modal(monkeypatch, worker)

    result = call_modal_worker_dispatch(
        "frontier-app",
        {
            "method": "GET",
            "path": "/liveness_check",
            "query_string": "",
            "headers": {},
            "body": b"",
        },
        environment_name="testing",
        timeout_seconds=1.0,
    )

    assert result["status_code"] == 200
    assert worker.async_calls == 1
    assert worker.sync_calls == 0


def test_call_modal_worker_dispatch_cancels_hung_remote_aio(monkeypatch):
    worker = FakeWorkerDispatch(
        results=[{"status_code": 200, "body": b"OK", "headers": []}],
        hang_remote=True,
    )
    install_fake_modal(monkeypatch, worker)

    with pytest.raises(TimeoutError):
        call_modal_worker_dispatch(
            "frontier-app",
            {
                "method": "GET",
                "path": "/liveness_check",
                "query_string": "",
                "headers": {},
                "body": b"",
            },
            timeout_seconds=0.03,
        )

    assert worker.remote_started.is_set()
    assert worker.remote_cancelled.wait(timeout=1.0)


def test_call_modal_function_enforces_hard_deadline_on_cancel_resistant_work(
    monkeypatch,
):
    clock = [100.0]
    runner = _ModalAsyncRunner(time_source=lambda: clock[0])
    monkeypatch.setattr(worker_dispatch, "_MODAL_ASYNC_RUNNER", runner)
    release = threading.Event()
    worker = FakeWorkerDispatch(
        results=[{"status_code": 200, "body": b"OK", "headers": []}],
        hang_remote=True,
        resist_cancel=True,
        release_hang_event=release,
    )
    install_fake_modal(monkeypatch, worker)

    started_at = time.monotonic()
    try:
        with pytest.raises(TimeoutError, match="did not unwind"):
            call_modal_worker_dispatch(
                "frontier-app",
                {
                    "method": "GET",
                    "path": "/liveness_check",
                    "query_string": "",
                    "headers": {},
                    "body": b"",
                },
                timeout_seconds=0.05,
            )
        elapsed = time.monotonic() - started_at
        assert elapsed < 1.0
        assert worker.remote_started.wait(timeout=1.0)
        assert worker.remote_cancelled.wait(timeout=1.0)
        assert runner.abandoned_call_count() == 1
        clock[0] = 135.0
        assert runner.abandoned_duration() == 35.0
    finally:
        release.set()
        deadline = time.monotonic() + 2.0
        while (
            runner.abandoned_call_count() > 0 and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        runner.close()
    assert runner.abandoned_call_count() == 0
    assert runner.abandoned_duration() == 0.0


def test_synchronicity_bridge_preserves_abandonment_during_sdk_cleanup(
    monkeypatch,
):
    clock = [100.0]
    runner = _ModalAsyncRunner(time_source=lambda: clock[0])
    monkeypatch.setattr(worker_dispatch, "_MODAL_ASYNC_RUNNER", runner)
    sync = synchronicity.Synchronizer()
    started = threading.Event()
    cancel_seen = threading.Event()
    release_cleanup = threading.Event()

    async def _slow_cleanup_remote():
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancel_seen.set()
            while not release_cleanup.is_set():
                await asyncio.sleep(0.01)
            raise

    wrapped = sync.create_blocking(_slow_cleanup_remote)

    class _SyncBridgeFunction:
        remote = wrapped

    try:
        with pytest.raises(TimeoutError, match="did not unwind"):
            call_modal_function(
                _SyncBridgeFunction(),
                timeout_seconds=0.05,
                cancellation_grace_seconds=0.05,
            )
        assert started.wait(timeout=1.0)
        assert cancel_seen.wait(timeout=1.0)
        # Wait past synchronicity's normal wakeup window; without a second
        # task.cancel(), abandonment tracking must remain active while the
        # underlying SDK task is still finishing cleanup.
        time.sleep(0.15)
        assert runner.abandoned_call_count() == 1
        clock[0] = 140.0
        assert runner.abandoned_duration() == 40.0
    finally:
        release_cleanup.set()
        deadline = time.monotonic() + 2.0
        while (
            runner.abandoned_call_count() > 0 and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        runner.close()
        sync._close_loop()

    assert runner.abandoned_call_count() == 0
    assert runner.abandoned_duration() == 0.0


def test_overlapping_abandoned_tasks_track_individual_age_not_total_span(
    monkeypatch,
):
    clock = [100.0]
    runner = _ModalAsyncRunner(time_source=lambda: clock[0])
    monkeypatch.setattr(worker_dispatch, "_MODAL_ASYNC_RUNNER", runner)
    releases: list[threading.Event] = []

    def _start_abandoned(now_value: float) -> threading.Event:
        clock[0] = now_value
        release = threading.Event()
        releases.append(release)
        worker = FakeWorkerDispatch(
            results=[{"status_code": 200, "body": b"OK", "headers": []}],
            hang_remote=True,
            resist_cancel=True,
            release_hang_event=release,
        )
        install_fake_modal(monkeypatch, worker)
        with pytest.raises(TimeoutError, match="did not unwind"):
            call_modal_worker_dispatch(
                "frontier-app",
                {
                    "method": "GET",
                    "path": "/liveness_check",
                    "query_string": "",
                    "headers": {},
                    "body": b"",
                },
                timeout_seconds=0.02,
            )
        assert worker.remote_started.wait(timeout=1.0)
        return release

    try:
        # Simulate 20-second cleanup tasks arriving every 15 seconds: once
        # earlier tasks finish, the abandoned duration must reflect ONLY the
        # oldest still-running task (<= 20s), never accumulating across
        # completed predecessors.
        r1 = _start_abandoned(100.0)
        r2 = _start_abandoned(115.0)
        assert runner.abandoned_call_count() == 2
        clock[0] = 120.0
        r1.set()
        deadline = time.monotonic() + 2.0
        while (
            runner.abandoned_call_count() > 1 and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        assert runner.abandoned_call_count() == 1
        assert runner.abandoned_duration() == 5.0

        r3 = _start_abandoned(130.0)
        clock[0] = 135.0
        r2.set()
        deadline = time.monotonic() + 2.0
        while (
            runner.abandoned_call_count() > 1 and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        assert runner.abandoned_call_count() == 1
        assert runner.abandoned_duration() == 5.0

        r3.set()
        deadline = time.monotonic() + 2.0
        while (
            runner.abandoned_call_count() > 0 and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        assert runner.abandoned_call_count() == 0
        assert runner.abandoned_duration() == 0.0
    finally:
        for release in releases:
            release.set()
        deadline = time.monotonic() + 2.0
        while (
            runner.abandoned_call_count() > 0 and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        runner.close()


def test_abandoned_task_has_strong_reference_across_gc(monkeypatch):
    runner = _ModalAsyncRunner()
    monkeypatch.setattr(worker_dispatch, "_MODAL_ASYNC_RUNNER", runner)
    release = threading.Event()
    worker = FakeWorkerDispatch(
        results=[{"status_code": 200, "body": b"OK", "headers": []}],
        hang_remote=True,
        resist_cancel=True,
        release_hang_event=release,
    )
    install_fake_modal(monkeypatch, worker)

    try:
        with pytest.raises(TimeoutError, match="did not unwind"):
            call_modal_worker_dispatch(
                "frontier-app",
                {
                    "method": "GET",
                    "path": "/liveness_check",
                    "query_string": "",
                    "headers": {},
                    "body": b"",
                },
                timeout_seconds=0.02,
            )
        assert worker.remote_started.wait(timeout=1.0)
        gc.collect()
        assert runner.abandoned_call_count() == 1
        assert len(runner._strong_tasks) == 1
    finally:
        release.set()
        deadline = time.monotonic() + 2.0
        while (
            runner.abandoned_call_count() > 0 and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        runner.close()

    assert runner.abandoned_call_count() == 0
    assert len(runner._strong_tasks) == 0


def test_immediate_sdk_timeout_error_not_misclassified_as_abandoned(
    monkeypatch,
):
    runner = _ModalAsyncRunner()
    monkeypatch.setattr(worker_dispatch, "_MODAL_ASYNC_RUNNER", runner)
    worker = FakeWorkerDispatch(
        results=[TimeoutError("upstream rpc timeout")],
    )
    install_fake_modal(monkeypatch, worker)

    try:
        with pytest.raises(TimeoutError, match="upstream rpc timeout"):
            call_modal_worker_dispatch(
                "frontier-app",
                {
                    "method": "GET",
                    "path": "/liveness_check",
                    "query_string": "",
                    "headers": {},
                    "body": b"",
                },
                timeout_seconds=5.0,
            )
        assert runner.abandoned_call_count() == 0
        assert runner.abandoned_duration() == 0.0
    finally:
        runner.close()


def test_call_modal_function_rejects_non_positive_or_non_finite_timeout():
    called = []

    class DummyFn:
        def remote(self):
            called.append(True)

    with pytest.raises(TimeoutError):
        call_modal_function(DummyFn(), timeout_seconds=0.0)
    with pytest.raises(ValueError, match="finite"):
        call_modal_function(DummyFn(), timeout_seconds=float("nan"))
    with pytest.raises(ValueError, match="finite"):
        call_modal_function(DummyFn(), timeout_seconds=float("inf"))
    assert called == []


def test_call_modal_worker_dispatch_shares_exact_remaining_deadline_with_fallback(
    monkeypatch,
):
    clock = [100.0]
    recorded_timeouts = []

    class _SyncAsyncCallable:
        def __init__(self, async_fn):
            self._async_fn = async_fn

        def __call__(self, *args, **kwargs):
            raise AssertionError("timed call must use remote.aio")

        async def aio(self, *args, **kwargs):
            return await self._async_fn(*args, **kwargs)

    async def _cls_not_found(_payload):
        # Advance clock by 0.75s during lazy hydration before NotFoundError.
        clock[0] += 0.75
        raise FakeModalNotFoundError("no HouseholdWorker class")

    async def _fallback_ok(_payload):
        return {"status_code": 200, "body": b"OK", "headers": []}

    class _FakeCls:
        @staticmethod
        def from_name(app_name, cls_name, **kwargs):
            return lambda: type(
                "Inst",
                (),
                {
                    "handle_household_request": type(
                        "Method",
                        (),
                        {"remote": _SyncAsyncCallable(_cls_not_found)},
                    )()
                },
            )()

    class _FakeFunction:
        @staticmethod
        def from_name(app_name, function_name, **kwargs):
            return type(
                "Fn",
                (),
                {"remote": _SyncAsyncCallable(_fallback_ok)},
            )()

    import sys
    import types

    monkeypatch.setitem(
        sys.modules,
        "modal",
        types.SimpleNamespace(
            Cls=_FakeCls,
            Function=_FakeFunction,
            exception=types.SimpleNamespace(
                NotFoundError=FakeModalNotFoundError
            ),
        ),
    )
    monkeypatch.setattr(worker_dispatch, "_monotonic", lambda: clock[0])
    real_call = worker_dispatch.call_modal_function

    def spy(function, *args, timeout_seconds=None, **kwargs):
        recorded_timeouts.append(timeout_seconds)
        return real_call(
            function, *args, timeout_seconds=timeout_seconds, **kwargs
        )

    monkeypatch.setattr(worker_dispatch, "call_modal_function", spy)

    result = call_modal_worker_dispatch(
        "legacy-app",
        {
            "method": "GET",
            "path": "/liveness_check",
            "query_string": "",
            "headers": {},
            "body": b"",
        },
        timeout_seconds=2.0,
    )

    assert result["status_code"] == 200
    assert recorded_timeouts == [2.0, 1.25]


def test_call_modal_worker_dispatch_fails_fast_when_budget_exhausted_before_fallback(
    monkeypatch,
):
    clock = [100.0]
    fallback_lookups = []

    class _SyncAsyncCallable:
        def __init__(self, async_fn):
            self._async_fn = async_fn

        def __call__(self, *args, **kwargs):
            raise AssertionError("timed call must use remote.aio")

        async def aio(self, *args, **kwargs):
            return await self._async_fn(*args, **kwargs)

    async def _cls_not_found_late(_payload):
        clock[0] += 2.5
        raise FakeModalNotFoundError("no HouseholdWorker class")

    class _FakeCls:
        @staticmethod
        def from_name(app_name, cls_name, **kwargs):
            return lambda: type(
                "Inst",
                (),
                {
                    "handle_household_request": type(
                        "Method",
                        (),
                        {"remote": _SyncAsyncCallable(_cls_not_found_late)},
                    )()
                },
            )()

    class _FakeFunction:
        @staticmethod
        def from_name(app_name, function_name, **kwargs):
            fallback_lookups.append((app_name, function_name))
            raise AssertionError("fallback lookup must not run after budget")

    import sys
    import types

    monkeypatch.setitem(
        sys.modules,
        "modal",
        types.SimpleNamespace(
            Cls=_FakeCls,
            Function=_FakeFunction,
            exception=types.SimpleNamespace(
                NotFoundError=FakeModalNotFoundError
            ),
        ),
    )
    monkeypatch.setattr(worker_dispatch, "_monotonic", lambda: clock[0])

    with pytest.raises(TimeoutError, match="timed out after 2s"):
        call_modal_worker_dispatch(
            "legacy-app",
            {
                "method": "GET",
                "path": "/liveness_check",
                "query_string": "",
                "headers": {},
                "body": b"",
            },
            timeout_seconds=2.0,
        )

    assert fallback_lookups == []
