"""What a caller gets, and what is left behind, for each way a Modal call can
end. These use the gateway's own Modal calls, with a fake Modal SDK."""

import concurrent.futures
import json
import threading
import time

from flask import Response
import pytest

from policyengine_household_failover import cloud_run_gateway as gateway
from tests.fixtures.modal_fakes import FakeWorkerDispatch, install_fake_modal
from tests.unit.failover.test_cloud_run_gateway import _manifest


HOUSEHOLD = {"people": {"you": {"age": {"2026": 40}}}}
ANSWER = {
    "status_code": 200,
    "body": b'{"result": {"people": {"you": {"age": {"2026": 40}}}}}',
    "headers": [("Content-Type", "application/json"), ("X-Model", "us")],
}
REQUEST_SLOTS = gateway.MODAL_EXECUTOR_MAX_WORKERS
PROBE_SLOTS = gateway.MODAL_PROBE_EXECUTOR_MAX_WORKERS


def free_slots(semaphore):
    count = 0
    while semaphore.acquire(blocking=False):
        count += 1
    for _ in range(count):
        semaphore.release()
    return count


def wait_for_slots(semaphore, expected):
    deadline = time.monotonic() + 5
    while (free := free_slots(semaphore)) != expected:
        assert time.monotonic() < deadline, f"{free} of {expected} slots free"
        time.sleep(0.01)


@pytest.fixture
def modal_case(monkeypatch):
    monkeypatch.setattr(gateway, "_restarting", False)
    workers = []

    def make(*, results=(ANSWER,), timeout=5, probes=False, **options):
        worker = FakeWorkerDispatch(results=list(results), **options)
        workers.append(worker)
        install_fake_modal(monkeypatch, worker)
        clock = [1000.0]
        worker.clock = clock
        worker.restarts = []
        worker.circuits = gateway.CircuitRegistry(time_source=lambda: clock[0])
        seams = (
            {"modal_request": lambda *args: Response("answer")}
            if probes
            else {
                "modal_health_probe": lambda name: None,
                "modal_canary_probe": lambda: None,
            }
        )
        app = gateway.create_gateway_app(
            manifest_loader=_manifest,
            fallback_request=lambda *args: Response("backup", status=200),
            fallback_warmup=lambda resolved: None,
            modal_status_checker=lambda: {},
            circuit_registry=worker.circuits,
            modal_request_timeout_seconds=timeout,
            # Short only where probes hang. A healthy probe that misses its
            # limit on a busy machine would open the circuit.
            modal_probe_timeout_seconds=0.05 if probes else 5,
            modal_canary_timeout_seconds=0.05 if probes else 5,
            restart_process=lambda: worker.restarts.append(True),
            **seams,
        )
        worker.post = lambda: app.test_client().post(
            "/us/calculate", json={"household": HOUSEHOLD}
        )
        return worker

    yield make
    for worker in workers:
        worker.release.set()
    wait_for_slots(gateway._MODAL_EXECUTOR_SEMAPHORE, REQUEST_SLOTS)
    wait_for_slots(gateway._MODAL_PROBE_EXECUTOR_SEMAPHORE, PROBE_SLOTS)


def assert_unavailable(response):
    assert response.status_code == 503
    assert response.json["code"] == "backend_unavailable"
    assert response.headers["Retry-After"] == "10"


# The second case takes a while but ends within the gateway's limit.
@pytest.mark.parametrize("delay", [0, 0.5])
def test_answer_reaches_caller_unchanged(modal_case, delay):
    worker = modal_case(delay_seconds=delay)
    response = worker.post()
    assert response.status_code == 200
    assert response.data == ANSWER["body"]
    assert response.headers["X-Model"] == "us"
    assert response.headers["X-PolicyEngine-Backend"] == "modal"
    [payload] = worker.payloads
    assert json.loads(payload["body"]) == {"household": HOUSEHOLD}
    # The request itself is sent with no deadline.
    assert worker.get_timeouts == [None]


def test_failed_call_is_not_repeated(modal_case):
    worker = modal_case(results=[RuntimeError("made-up Modal error")])
    assert_unavailable(worker.post())
    assert worker.calls == 1
    wait_for_slots(gateway._MODAL_EXECUTOR_SEMAPHORE, REQUEST_SLOTS)


def test_hung_call_is_answered_and_not_repeated(modal_case):
    worker = modal_case(hang_at="spawn", timeout=0.1)
    started = time.monotonic()
    assert_unavailable(worker.post())
    assert time.monotonic() - started < 2
    assert free_slots(gateway._MODAL_EXECUTOR_SEMAPHORE) == REQUEST_SLOTS - 1
    worker.release.set()
    wait_for_slots(gateway._MODAL_EXECUTOR_SEMAPHORE, REQUEST_SLOTS)
    assert worker.calls == 1


def test_many_hung_calls_restart_the_process_once(modal_case, monkeypatch):
    worker = modal_case(hang_at="spawn", timeout=1)
    count = REQUEST_SLOTS + 8
    barrier = threading.Barrier(count)

    def post():
        barrier.wait(timeout=5)
        return worker.post()

    with concurrent.futures.ThreadPoolExecutor(count) as pool:
        for reply in [pool.submit(post) for _ in range(count)]:
            assert_unavailable(reply.result())
    assert free_slots(gateway._MODAL_EXECUTOR_SEMAPHORE) == 0
    # Not stuck yet: a slow calculation could still be running.
    assert worker.restarts == []

    monkeypatch.setattr(gateway, "MODAL_STUCK_SECONDS", 0)
    for _ in range(3):
        assert_unavailable(worker.post())
    assert worker.restarts == [True]


@pytest.mark.parametrize("hang_at", ["spawn", "get"])
@pytest.mark.parametrize("circuit_open", [False, True])
def test_hung_probes_give_their_slots_back(modal_case, hang_at, circuit_open):
    """With every probe slot taken, an open circuit could never close."""
    worker = modal_case(probes=True, hang_at=hang_at)
    if circuit_open:
        worker.circuits.open("current")
    for _ in range(PROBE_SLOTS + 1):
        worker.clock[0] += gateway.MODAL_MIN_OPEN_SECONDS + 1
        assert worker.post().status_code == 200
        # Every probe ran and was given up on, none was skipped.
        wait_for_slots(gateway._MODAL_PROBE_EXECUTOR_SEMAPHORE, PROBE_SLOTS)

    # Modal answers again. The canary's own reply is {"ok": True}.
    worker.hang_at = None
    worker.results = [{**ANSWER, "ok": True}]
    for _ in range(gateway.MODAL_RECOVERY_SUCCESSES):
        worker.clock[0] += gateway.MODAL_MIN_OPEN_SECONDS + 1
        response = worker.post()
    assert response.headers["X-PolicyEngine-Backend"] == "modal"
    assert not worker.circuits.is_open("current")
