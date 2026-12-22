import concurrent.futures
from contextlib import suppress
import http.client
import os
import signal
import socket
import subprocess
import sys
import threading
import time

from flask import Response, request
import pytest

from policyengine_household_failover import cloud_run_gateway as gateway


def make_app():
    from tests.unit.failover.test_cloud_run_gateway import _manifest

    gateway.MODAL_STUCK_CALL_LIMIT = gateway.MODAL_EXECUTOR_MAX_WORKERS
    gateway.MODAL_STUCK_SECONDS = 0.05
    gateway.RESTART_EXIT_SECONDS = 1.5
    started = threading.Event()
    triggered = threading.Event()

    def modal(app_name, payload):
        if payload["path"] == "hang":
            threading.Event().wait()
        return Response(str(os.getpid()))

    app = gateway.create_gateway_app(
        manifest_loader=_manifest,
        modal_request=modal,
        modal_request_timeout_seconds=0.02,
        modal_health_probe=lambda name: None,
        modal_canary_probe=lambda: None,
        modal_status_checker=lambda: {},
        fallback_request=lambda *args: Response(status=500),
        fallback_warmup=lambda resolved: None,
    )

    @app.get("/slow")
    def slow():
        started.set()
        assert triggered.wait(5)
        time.sleep(0.1)
        return str(os.getpid())

    @app.get("/ready")
    def ready():
        assert started.wait(5)
        return "ready"

    @app.after_request
    def release_slow(response):
        if request.path == "/trigger":
            triggered.set()
        return response

    return app


@pytest.mark.timeout(20)
def test_gateway_worker_replaced(capfd):
    def get(path):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=6)
        try:
            conn.request("GET", path, headers={"Connection": "close"})
            response = conn.getresponse()
            return response.status, response.read()
        finally:
            conn.close()

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        fd = listener.fileno()
        master = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "gunicorn",
                "-b",
                f"fd://{fd}",
                "-k",
                "gthread",
                "-w",
                "1",
                "--threads",
                "16",
                "--graceful-timeout",
                "1",
                "tests.unit.failover.test_gateway_restart:make_app()",
            ],
            pass_fds=(fd,),
            start_new_session=True,
        )
    try:
        status, old = get("/pid")
        assert status == 200
        for _ in range(gateway.MODAL_EXECUTOR_MAX_WORKERS):
            assert get("/hang")[0] == 503
        time.sleep(0.1)
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            slow = pool.submit(get, "/slow")
            assert get("/ready")[0] == 200
            assert get("/trigger")[0] == 503
            assert slow.result() == (200, old)
        # A fresh connection should queue on the master's listening socket.
        status, new = get("/pid")
        assert status == 200 and new != old
        with pytest.raises(ProcessLookupError):
            os.kill(int(old), 0)
        assert "exited with code 1." in capfd.readouterr().err
    finally:
        master.terminate()
        try:
            master.wait(timeout=4)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(master.pid, signal.SIGKILL)
            master.wait()
