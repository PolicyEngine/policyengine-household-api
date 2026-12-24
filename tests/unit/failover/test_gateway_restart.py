import concurrent.futures
from contextlib import suppress
import http.client
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
import time
import types

from flask import Response, request
import pytest

from policyengine_household_failover import cloud_run_gateway as gateway
from policyengine_household_failover import gunicorn_config
from policyengine_household_failover import slack_notifications


START_SCRIPT = Path(__file__).parents[3] / "gcp/cloud_run/gateway_start.sh"


@pytest.fixture(autouse=True)
def alert_pool(monkeypatch):
    """An ending process shuts its alert pool down, so use a spare one."""
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        monkeypatch.setattr(slack_notifications, "_EXECUTOR", pool)
        yield pool


def start_script_config(tmp_path):
    """Return the ``--config`` value the start script gives Gunicorn."""
    fake = tmp_path / "gunicorn"
    fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    fake.chmod(0o755)
    path = f"{tmp_path}{os.pathsep}{os.environ['PATH']}"
    args = subprocess.run(
        ["bash", str(START_SCRIPT)],
        env={**os.environ, "PATH": path},
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    ).stdout.splitlines()
    return args[args.index("--config") + 1]


@pytest.mark.parametrize(
    "restarting,booted,expected",
    [
        (True, True, [1]),
        # An ordinary stop.
        (False, True, []),
        # The gateway failed to load.
        (True, False, []),
    ],
)
def test_worker_exit_ends_only_a_restarting_process(
    monkeypatch, restarting, booted, expected
):
    codes = []
    monkeypatch.setattr(gateway, "_restarting", restarting)
    monkeypatch.setattr(os, "_exit", codes.append)
    gunicorn_config.worker_exit(None, types.SimpleNamespace(booted=booted))
    assert codes == expected


def test_drain_outlasts_a_modal_call_and_last_resort_outlasts_the_drain():
    assert (
        gateway.RESTART_EXIT_SECONDS
        > gunicorn_config.graceful_timeout + gateway.RESTART_ALERT_WAIT_SECONDS
        > gunicorn_config.graceful_timeout
        > gateway.MODAL_REQUEST_TIMEOUT_SECONDS
    )


def test_restart_has_a_last_resort(monkeypatch):
    """A timer ends the process if Gunicorn never does."""
    sent = []
    ended = threading.Event()
    monkeypatch.setattr(gateway, "RESTART_EXIT_SECONDS", 0.01)
    monkeypatch.setattr(os, "kill", lambda *args: sent.append(args))
    monkeypatch.setattr(os, "_exit", lambda code: ended.set())
    gateway._restart_process()
    assert sent == [(os.getpid(), signal.SIGTERM)]
    assert ended.wait(5)


def test_restart_stops_even_without_its_timer(monkeypatch):
    sent = []

    def no_timer(*args, **kwargs):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading, "Timer", no_timer)
    monkeypatch.setattr(os, "kill", lambda *args: sent.append(args))
    gateway._restart_process()
    assert sent == [(os.getpid(), signal.SIGTERM)]


@pytest.mark.parametrize("wait,expected", [(5, [True]), (0.05, [False])])
def test_ending_process_waits_briefly_for_its_alert(
    monkeypatch, alert_pool, wait, expected
):
    release = threading.Event()
    exits = []
    monkeypatch.setattr(gateway, "_restarting", True)
    monkeypatch.setattr(gateway, "RESTART_ALERT_WAIT_SECONDS", wait)
    alert = alert_pool.submit(release.wait, 10)
    monkeypatch.setattr(os, "_exit", lambda code: exits.append(alert.done()))
    if expected == [True]:
        threading.Timer(0.2, release.set).start()
    gateway.end_process_if_restarting()
    release.set()
    assert exits == expected


def make_app():
    from tests.unit.failover.test_cloud_run_gateway import _manifest

    gateway.MODAL_STUCK_CALL_LIMIT = gateway.MODAL_EXECUTOR_MAX_WORKERS
    gateway.MODAL_STUCK_SECONDS = 0.05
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
def test_gateway_worker_replaced(capfd, tmp_path):
    """A stuck process ends with its drain, and a new one takes over.

    The 110-second last resort stays as it is, so requests here run out of
    time if the process doesn't end by itself.
    """
    config = start_script_config(tmp_path)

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
                "--config",
                config,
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
