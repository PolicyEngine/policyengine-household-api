"""Shared fake of the ``modal`` SDK for unit tests.

Production code imports ``modal`` lazily inside functions, so patching
``sys.modules["modal"]`` with :func:`install_fake_modal` makes those lazy
imports resolve to the fake. The fake covers the worker-dispatch surface:
``modal.Cls.from_name`` / ``modal.Function.from_name`` lookups (including
the pre-#1528 function-shaped fallback), ``.remote`` and
``.spawn.aio()`` / ``.get.aio(timeout=...)`` invocation, and
``modal.exception.NotFoundError``.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
import types
from dataclasses import dataclass, field
from typing import Any


class FakeModalNotFoundError(Exception):
    """Stands in for ``modal.exception.NotFoundError``."""


@dataclass
class FakeWorkerDispatch:
    """Scripted worker behavior for the fake modal SDK.

    ``results`` holds one entry per successive dispatch: a raw worker result
    dict to return, or an exception instance to raise. The final entry
    repeats once the list is exhausted. When a lookup error is set, the
    corresponding ``from_name`` lookup raises it instead of resolving.
    """

    results: list[Any]
    expected_app_name: str | None = None
    expected_environment_name: str | None = None
    cls_lookup_error: Exception | None = None
    function_lookup_error: Exception | None = None
    # How long the class-based worker takes to turn out to be missing.
    missing_class_after: float | None = None
    # The step that never returns: "spawn" or "get". ``remote`` does both.
    hang_at: str | None = None
    # How long a "remote" call takes.
    delay_seconds: float = 0
    release: threading.Event = field(default_factory=threading.Event)
    calls: int = 0
    get_timeouts: list[float | None] = field(default_factory=list)
    payloads: list[Any] = field(default_factory=list)

    def dispatch(self, payload: dict, timeout: float | None) -> dict:
        self.calls += 1
        self.get_timeouts.append(timeout)
        self.payloads.append(payload)
        result = self.results[min(self.calls - 1, len(self.results) - 1)]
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


def install_fake_modal(monkeypatch, worker: FakeWorkerDispatch) -> None:
    async def _hang_if(step):
        if worker.hang_at == step:
            await asyncio.Event().wait()

    def _fake_method(is_class=False):
        def remote(payload=None):
            if worker.hang_at is not None:
                # ``remote`` covers every step. A blocked thread can't be
                # cancelled, so the test releases it.
                worker.release.wait()
            time.sleep(worker.delay_seconds)
            return worker.dispatch(payload, None)

        async def spawn(payload=None):
            if is_class and worker.missing_class_after is not None:
                await asyncio.sleep(worker.missing_class_after)
                raise FakeModalNotFoundError("no HouseholdWorker class")
            await _hang_if("spawn")

            async def get(timeout=None):
                await _hang_if("get")
                return worker.dispatch(payload, timeout)

            return types.SimpleNamespace(get=types.SimpleNamespace(aio=get))

        return types.SimpleNamespace(
            remote=remote, spawn=types.SimpleNamespace(aio=spawn)
        )

    class _FakeInstance:
        handle_household_request = _fake_method(is_class=True)

    class _FakeCls:
        @staticmethod
        def from_name(app_name, cls_name, environment_name=None):
            assert cls_name == "HouseholdWorker"
            worker.check_lookup(app_name, environment_name)
            if worker.cls_lookup_error is not None:
                raise worker.cls_lookup_error
            return _FakeInstance

    class _FakeFunction:
        @staticmethod
        def from_name(app_name, function_name, environment_name=None):
            assert function_name in ("handle_household_request", "ping")
            worker.check_lookup(app_name, environment_name)
            if worker.function_lookup_error is not None:
                raise worker.function_lookup_error
            return _fake_method()

    fake_modal = types.SimpleNamespace(
        Cls=_FakeCls,
        Function=_FakeFunction,
        exception=types.SimpleNamespace(
            NotFoundError=FakeModalNotFoundError,
        ),
    )
    monkeypatch.setitem(sys.modules, "modal", fake_modal)
