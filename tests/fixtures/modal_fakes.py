"""Shared fake of the ``modal`` SDK for unit tests.

Production code imports ``modal`` lazily inside functions, so patching
``sys.modules["modal"]`` with :func:`install_fake_modal` makes those lazy
imports resolve to the fake. The fake covers the worker-dispatch and canary
surfaces: ``modal.Cls.from_name`` / ``modal.Function.from_name`` lookups
(including the pre-#1528 function-shaped fallback), canonical synchronous
``.remote`` and async ``.remote.aio`` invocation, configurable cooperative
and cancellation-resistant hangs, and ``modal.exception.NotFoundError``.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import types
from dataclasses import dataclass, field
from typing import Any


class FakeModalNotFoundError(Exception):
    """Stands in for ``modal.exception.NotFoundError``."""


@dataclass
class FakeWorkerDispatch:
    """Scripted worker and canary behavior for the fake modal SDK.

    ``results`` holds one entry per successive worker dispatch: a raw worker
    result dict to return, or an exception instance to raise. The final entry
    repeats once the list is exhausted. ``canary_results`` scripts responses
    for canary function invocations when configured. When a lookup error is
    set, the corresponding ``from_name`` lookup raises it instead of resolving.
    """

    results: list[Any] = field(default_factory=list)
    canary_results: list[Any] = field(default_factory=list)
    canary_app_name: str | None = None
    canary_function_name: str = "ping"
    expected_app_name: str | None = None
    expected_environment_name: str | None = None
    cls_lookup_error: Exception | None = None
    function_lookup_error: Exception | None = None
    hang_remote: bool = False
    resist_cancel: bool = False
    hang_canary: bool = False
    release_hang_event: threading.Event | None = None
    calls: int = 0
    canary_calls: int = 0
    sync_calls: int = 0
    async_calls: int = 0
    received_payloads: list[Any] = field(default_factory=list)
    lookup_calls: list[tuple[str, str, str, str | None]] = field(
        default_factory=list
    )
    remote_started: threading.Event = field(default_factory=threading.Event)
    remote_cancelled: threading.Event = field(default_factory=threading.Event)

    def dispatch(self, payload: Any, *, is_async: bool = False) -> Any:
        self.calls += 1
        if is_async:
            self.async_calls += 1
        else:
            self.sync_calls += 1
        self.received_payloads.append(payload)
        result = self.results[min(self.calls - 1, len(self.results) - 1)]
        if isinstance(result, Exception):
            raise result
        return result

    def dispatch_canary(self, *, is_async: bool = False) -> Any:
        self.canary_calls += 1
        if is_async:
            self.async_calls += 1
        else:
            self.sync_calls += 1
        if self.canary_results:
            result = self.canary_results[
                min(self.canary_calls - 1, len(self.canary_results) - 1)
            ]
        else:
            result = self.results[
                min(self.canary_calls - 1, len(self.results) - 1)
            ]
        if isinstance(result, Exception):
            raise result
        return result

    def check_lookup(
        self, app_name: str, environment_name: str | None
    ) -> None:
        if self.expected_app_name is not None:
            assert app_name == self.expected_app_name
        if self.expected_environment_name is not None:
            assert environment_name == self.expected_environment_name


async def _hang_coro(
    *,
    started: threading.Event,
    cancelled: threading.Event,
    resist_cancel: bool,
    release_event: threading.Event | None,
) -> None:
    started.set()
    if not resist_cancel:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
    while release_event is None or not release_event.is_set():
        try:
            await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            cancelled.set()
            continue


def install_fake_modal(monkeypatch, worker: FakeWorkerDispatch) -> None:
    class _SyncAsyncCallable:
        def __init__(self, sync_callback, async_callback=None):
            self._sync_callback = sync_callback
            self._async_callback = async_callback

        def __call__(self, *args, **kwargs):
            return self._sync_callback(*args, **kwargs)

        async def aio(self, *args, **kwargs):
            if self._async_callback is not None:
                return await self._async_callback(*args, **kwargs)
            return self._sync_callback(*args, **kwargs)

    async def _worker_remote_async(payload):
        if worker.hang_remote:
            await _hang_coro(
                started=worker.remote_started,
                cancelled=worker.remote_cancelled,
                resist_cancel=worker.resist_cancel,
                release_event=worker.release_hang_event,
            )
        worker.remote_started.set()
        return worker.dispatch(payload, is_async=True)

    async def _canary_remote_async():
        if worker.hang_canary:
            await _hang_coro(
                started=worker.remote_started,
                cancelled=worker.remote_cancelled,
                resist_cancel=worker.resist_cancel,
                release_event=worker.release_hang_event,
            )
        worker.remote_started.set()
        return worker.dispatch_canary(is_async=True)

    class _FakeWorkerMethod:
        def __init__(self):
            self.remote = _SyncAsyncCallable(
                lambda payload: worker.dispatch(payload, is_async=False),
                _worker_remote_async,
            )

    class _FakeCanaryFunction:
        def __init__(self):
            self.remote = _SyncAsyncCallable(
                lambda: worker.dispatch_canary(is_async=False),
                _canary_remote_async,
            )

    class _FakeInstance:
        def __init__(self):
            self.handle_household_request = _FakeWorkerMethod()

    class _FakeCls:
        @staticmethod
        def from_name(app_name, cls_name, environment_name=None):
            worker.lookup_calls.append(
                ("Cls", app_name, cls_name, environment_name)
            )
            assert cls_name == "HouseholdWorker"
            worker.check_lookup(app_name, environment_name)
            if worker.cls_lookup_error is not None:
                raise worker.cls_lookup_error
            return _FakeInstance

    class _FakeFunction:
        @staticmethod
        def from_name(app_name, function_name, environment_name=None):
            worker.lookup_calls.append(
                ("Function", app_name, function_name, environment_name)
            )
            is_canary = function_name == worker.canary_function_name or (
                worker.canary_app_name is not None
                and app_name == worker.canary_app_name
            )
            if is_canary:
                if worker.expected_environment_name is not None:
                    assert environment_name == worker.expected_environment_name
                if worker.canary_app_name is not None:
                    assert app_name == worker.canary_app_name
                return _FakeCanaryFunction()
            assert function_name == "handle_household_request"
            worker.check_lookup(app_name, environment_name)
            if worker.function_lookup_error is not None:
                raise worker.function_lookup_error
            return _FakeWorkerMethod()

    fake_modal = types.SimpleNamespace(
        Cls=_FakeCls,
        Function=_FakeFunction,
        exception=types.SimpleNamespace(
            NotFoundError=FakeModalNotFoundError,
        ),
    )
    monkeypatch.setitem(sys.modules, "modal", fake_modal)
