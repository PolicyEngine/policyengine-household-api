import concurrent.futures
import http.client
import json
import sys
import threading
import time
import types

from flask import Response
import pytest
from policyengine_observability import ObservabilityConfig
from policyengine_observability import ObservabilityRuntime
from policyengine_observability import RequestObservabilityContext

from policyengine_household_common import worker_dispatch
from policyengine_household_failover.cloud_run_gateway import (
    CircuitRegistry,
    FallbackBackendUnavailable,
    GcsFailoverManifestLoader,
    ModalCircuitPolicy,
    ModalBackendUnavailable,
    ModalExecutorSaturated,
    _ExecutorMonitor,
    _PeerHealthStore,
    _modal_canary_confirms_outage,
    _run_modal_operation,
    call_cloud_run_worker,
    call_modal_worker,
    create_gateway_app,
    modal_status_summary,
    probe_modal_canary,
    probe_modal_worker,
    warm_cloud_run_worker,
)
from policyengine_household_failover.slack_notifications import (
    SlackFailoverNotifier,
)
from tests.fixtures.modal_fakes import (
    FakeModalNotFoundError,
    FakeWorkerDispatch,
    install_fake_modal,
)
from policyengine_household_common.cloud_run_responses import (
    STREAMED_RESPONSE_THRESHOLD_BYTES,
)
from policyengine_household_common.dispatch_codec import (
    encode_dispatch_response,
)
from policyengine_household_common.gateway import response_from_worker_result
from policyengine_household_common.routing_metadata import (
    MODAL_ROUTING_PAYLOAD_KEY,
)
from policyengine_household_failover.manifest import (
    FailoverManifestError,
    FailoverManifestReadError,
    ResolvedFailoverChannel,
)


def _manifest():
    return {
        "schema_version": 1,
        "environment": "testing",
        "generated_at": "2026-06-03T00:00:00+00:00",
        "channels": {
            "current": {
                "modal_app_name": "modal-current",
                "cloud_run_worker_url": "https://current.run.app",
                "package_versions": {"uk": "2.31.0", "us": "1.0.0"},
            },
            "frontier": {
                "modal_app_name": "modal-frontier",
                "cloud_run_worker_url": "https://frontier.run.app",
                "package_versions": {"uk": "2.88.18", "us": "2.0.0"},
            },
        },
    }


def _json_response(payload, status=200):
    return Response(
        json.dumps(payload),
        status=status,
        mimetype="application/json",
    )


def _resolved_channel():
    return ResolvedFailoverChannel(
        channel="current",
        requested_version="current",
        modal_app_name="modal-current",
        cloud_run_worker_url="https://current.run.app",
        package_versions={"uk": "2.31.0", "us": "1.0.0"},
    )


def _client(
    *,
    clock=None,
    modal_request=None,
    modal_health_probe=None,
    modal_canary_probe=None,
    fallback_request=None,
    modal_status_checker=None,
    fallback_warmup=None,
    circuit_policy=None,
    modal_timeout_seconds=None,
    modal_request_timeout_seconds=None,
    modal_probe_timeout_seconds=None,
    modal_canary_timeout_seconds=None,
    readiness_saturation_seconds=None,
    liveness_saturation_seconds=None,
    manifest_loader=None,
    client_id_attributor=None,
    request_records=None,
):
    app = create_gateway_app(
        manifest_loader=manifest_loader or _manifest,
        modal_request=modal_request
        or (lambda app_name, payload: _json_response({"backend": "modal"})),
        modal_health_probe=modal_health_probe or (lambda app_name: None),
        modal_canary_probe=modal_canary_probe or (lambda: None),
        fallback_request=fallback_request
        or (
            lambda resolved, payload: _json_response({"backend": "cloud_run"})
        ),
        modal_status_checker=modal_status_checker or (lambda: {}),
        fallback_warmup=fallback_warmup or (lambda resolved: None),
        circuit_registry=CircuitRegistry(time_source=clock),
        circuit_policy=circuit_policy,
        modal_timeout_seconds=modal_timeout_seconds,
        modal_request_timeout_seconds=modal_request_timeout_seconds,
        modal_probe_timeout_seconds=modal_probe_timeout_seconds,
        modal_canary_timeout_seconds=modal_canary_timeout_seconds,
        readiness_saturation_seconds=readiness_saturation_seconds,
        liveness_saturation_seconds=liveness_saturation_seconds,
        client_id_attributor=client_id_attributor,
    )
    if request_records is not None:
        runtime = app.extensions["policyengine_observability"]

        def capture_request_log(context):
            request_records.append(
                {
                    "log": context.as_log_record(
                        trace_id="test-trace",
                        span_id="test-span",
                    ),
                    "metric_attributes": context.metric_attributes(),
                    "span_attributes": context.span_attributes(),
                    "operation_attributes": dict(
                        context.operation_context.attributes
                        if context.operation_context is not None
                        else {}
                    ),
                }
            )

        runtime.emit_request_log = capture_request_log
    return app.test_client()


def _canary_failure():
    raise ModalBackendUnavailable("modal canary failed")


@pytest.fixture
def fake_fallback_worker_reply(monkeypatch):
    """Replace the gateway's HTTP call to the fallback worker with a fake.

    ``read`` receives the byte count the gateway asks for (``None`` for the
    whole reply) and returns the reply bytes, or raises.
    """

    def install(read):
        class FakeReply:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def read(self, amount=None):
                return read(amount)

        monkeypatch.setenv("HOUSEHOLD_FAILOVER_DISABLE_CLOUD_RUN_AUTH", "1")
        monkeypatch.setattr(
            "policyengine_household_failover.cloud_run_gateway."
            "urllib_request.urlopen",
            lambda request, timeout: FakeReply(),
        )

    return install


def test_gateway_routes_to_modal_when_health_probe_succeeds():
    response = _client().post("/us/calculate", json={"household": {}})

    assert response.status_code == 200
    assert response.get_json() == {"backend": "modal"}
    assert response.headers["X-PolicyEngine-Backend"] == "modal"
    assert response.headers["X-PolicyEngine-Primary-State"] == "healthy"
    assert response.headers["X-PolicyEngine-Route-Channel"] == "current"


def test_gateway_forwards_request_metadata_and_strips_version():
    requests = []
    client = _client(
        modal_request=lambda app_name, payload: (
            requests.append((app_name, payload))
            or _json_response({"backend": "modal"})
        )
    )

    response = client.post(
        "/us/calculate?mode=test",
        json={"version": "frontier", "household": {}},
        headers={"X-Test-Header": "forwarded"},
    )

    assert response.status_code == 200
    app_name, payload = requests[0]
    assert app_name == "modal-frontier"
    assert payload["method"] == "POST"
    assert payload["path"] == "us/calculate"
    assert payload["query_string"] == "mode=test"
    assert payload["headers"]["X-Test-Header"] == "forwarded"
    assert json.loads(payload["body"]) == {"household": {}}
    assert payload[MODAL_ROUTING_PAYLOAD_KEY] == {
        "requested_version": "frontier",
        "resolved_channel": "frontier",
    }


def test_gateway_keeps_version_on_non_versioned_route():
    requests = []
    client = _client(
        modal_request=lambda app_name, payload: (
            requests.append((app_name, payload))
            or _json_response({"backend": "modal"})
        )
    )

    response = client.post(
        "/us/metadata",
        json={"version": "frontier", "household": {}},
    )

    assert response.status_code == 200
    app_name, payload = requests[0]
    assert app_name == "modal-current"
    assert json.loads(payload["body"])["version"] == "frontier"
    assert payload[MODAL_ROUTING_PAYLOAD_KEY] == {
        "requested_version": "current",
        "resolved_channel": "current",
    }


def test_gateway_keeps_malformed_json_when_defaulting_to_current():
    requests = []
    client = _client(
        modal_request=lambda app_name, payload: (
            requests.append((app_name, payload))
            or _json_response({"backend": "modal"})
        )
    )

    response = client.post(
        "/us/calculate",
        data=b'{"version":',
        content_type="application/json",
    )

    assert response.status_code == 200
    app_name, payload = requests[0]
    assert app_name == "modal-current"
    assert payload["body"] == b'{"version":'


def test_gateway_routes_non_country_path_to_current():
    requests = []
    client = _client(
        modal_request=lambda app_name, payload: (
            requests.append((app_name, payload))
            or _json_response({"backend": "modal"})
        )
    )

    response = client.get("/specification")

    assert response.status_code == 200
    app_name, payload = requests[0]
    assert app_name == "modal-current"
    assert payload["path"] == "specification"


def test_gateway_readiness_fails_without_current_channel():
    manifest = _manifest()
    manifest["channels"]["current"] = None

    response = _client(manifest_loader=lambda: manifest).get(
        "/readiness_check"
    )

    assert response.status_code == 503
    assert response.get_json()["message"] == (
        "No current failover channel is configured"
    )


def test_gateway_rejects_unsupported_country_versions_path():
    response = _client().get("/versions/zz")

    assert response.status_code == 404
    assert response.get_json()["message"] == "Unsupported country `zz`"


def test_gateway_adds_validated_auth0_client_id_only_to_request_log():
    authorization = "Bearer signed.jwt.value"
    records = []

    def attribute_client_id(header):
        assert header == authorization
        return "client-a"

    response = _client(
        client_id_attributor=attribute_client_id,
        request_records=records,
    ).post(
        "/us/calculate",
        json={"household": {}},
        headers={"Authorization": authorization},
    )

    assert response.status_code == 200
    assert len(records) == 1
    request_record = records[0]
    request_log = request_record["log"]
    assert request_log["auth0_client_id"] == "client-a"
    assert request_log["status_code"] == 200
    assert request_log["duration_ms"] >= 0
    assert request_log["backend"] == "modal"
    assert "auth0_client_id" not in request_record["metric_attributes"]
    assert (
        "policyengine.auth0_client_id" not in request_record["span_attributes"]
    )
    assert "auth0_client_id" not in request_record["operation_attributes"]
    assert authorization not in json.dumps(request_log)


def test_gateway_uses_deployed_auth0_config_for_attribution(monkeypatch):
    monkeypatch.setenv("AUTH0_ADDRESS_NO_DOMAIN", "tenant.example")
    monkeypatch.setenv("AUTH0_AUDIENCE_NO_DOMAIN", "household-api")
    validator = object()
    calls = []
    records = []
    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway."
        "Auth0JWTBearerTokenValidator",
        lambda domain, audience: (
            calls.append(("configure", domain, audience)) or validator
        ),
    )
    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway."
        "authenticated_auth0_client_id",
        lambda authorization, configured_validator: (
            calls.append(("attribute", authorization, configured_validator))
            or "client-a"
        ),
    )

    response = _client(request_records=records).post(
        "/us/calculate",
        json={"household": {}},
        headers={"Authorization": "Bearer signed.jwt.value"},
    )

    assert response.status_code == 200
    assert calls == [
        ("configure", "tenant.example", "household-api"),
        ("attribute", "Bearer signed.jwt.value", validator),
    ]
    assert records[0]["log"]["auth0_client_id"] == "client-a"


def test_gateway_omits_auth0_client_id_when_attribution_is_unavailable():
    records = []

    response = _client(
        client_id_attributor=lambda _header: None,
        request_records=records,
    ).post(
        "/us/calculate",
        json={"household": {}},
        headers={"Authorization": "Bearer invalid-token"},
    )

    assert response.status_code == 200
    assert "auth0_client_id" not in records[0]["log"]


def test_gateway_attribution_failure_does_not_change_response(caplog):
    records = []

    def fail_attribution(_header):
        raise RuntimeError("attribution unavailable")

    response = _client(
        client_id_attributor=fail_attribution,
        request_records=records,
    ).post(
        "/us/calculate",
        json={"household": {}},
        headers={"Authorization": "Bearer do-not-log-this-token"},
    )

    assert response.status_code == 200
    assert "auth0_client_id" not in records[0]["log"]
    assert "do-not-log-this-token" not in caplog.text


def test_gateway_logs_auth0_client_id_for_gateway_error_response():
    records = []

    def unavailable_manifest():
        raise FailoverManifestError("manifest could not be loaded")

    response = _client(
        manifest_loader=unavailable_manifest,
        client_id_attributor=lambda _header: "client-a",
        request_records=records,
    ).post(
        "/us/calculate",
        json={"household": {}},
        headers={"Authorization": "Bearer signed.jwt.value"},
    )

    assert response.status_code == 503
    assert records[0]["log"]["auth0_client_id"] == "client-a"
    assert records[0]["log"]["status_code"] == 503


def test_gateway_routes_to_fallback_after_threshold_and_canary_failure():
    status_checks = []
    warmups = []

    client = _client(
        modal_request=lambda app_name, payload: (_ for _ in ()).throw(
            ModalBackendUnavailable("modal failed")
        ),
        modal_canary_probe=_canary_failure,
        modal_status_checker=lambda: status_checks.append("checked") or {},
        fallback_warmup=lambda resolved: warmups.append(resolved.channel),
    )

    for _ in range(9):
        response = client.post("/us/calculate", json={"household": {}})
        assert response.status_code == 503
        assert response.headers["X-PolicyEngine-Backend"] == "none"

    response = client.post("/us/calculate", json={"household": {}})

    assert response.status_code == 200
    assert response.get_json() == {"backend": "cloud_run"}
    assert response.headers["X-PolicyEngine-Backend"] == "cloud_run"
    assert response.headers["X-PolicyEngine-Primary-State"] == "unhealthy"
    assert status_checks == ["checked"]
    assert warmups == ["current"]


def test_gateway_sends_slack_alerts_for_confirmed_fallback(monkeypatch):
    alerts = []
    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway."
        "notify_failover_lifecycle_event",
        lambda event, **fields: alerts.append((event, fields)),
    )
    client = _client(
        modal_request=lambda app_name, payload: (_ for _ in ()).throw(
            ModalBackendUnavailable("modal failed")
        ),
        modal_canary_probe=_canary_failure,
    )

    for _ in range(9):
        client.post("/us/calculate", json={"household": {}})
    response = client.post("/us/calculate", json={"household": {}})

    assert response.status_code == 200
    assert response.headers["X-PolicyEngine-Backend"] == "cloud_run"
    assert alerts == [
        ("modal_circuit_opened", {"channel": "current"}),
        (
            "fallback_selected",
            {"reason": "modal_canary_confirmed", "channel": "current"},
        ),
    ]


def test_gateway_sends_slack_alert_for_forced_cloud_run_fallback(monkeypatch):
    monkeypatch.setenv("HOUSEHOLD_FAILOVER_FORCE_BACKEND", "cloud_run")
    alerts = []
    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway."
        "notify_failover_lifecycle_event",
        lambda event, **fields: alerts.append((event, fields)),
    )

    response = _client().post("/us/calculate", json={"household": {}})

    assert response.status_code == 200
    assert response.headers["X-PolicyEngine-Backend"] == "cloud_run"
    assert alerts == [
        (
            "fallback_selected",
            {"reason": "forced_cloud_run", "channel": "current"},
        ),
    ]


def test_gateway_sends_slack_alert_when_fallback_is_unavailable(monkeypatch):
    alerts = []
    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway."
        "notify_failover_lifecycle_event",
        lambda event, **fields: alerts.append((event, fields)),
    )
    client = _client(
        modal_request=lambda app_name, payload: (_ for _ in ()).throw(
            ModalBackendUnavailable("modal failed")
        ),
        modal_canary_probe=_canary_failure,
        fallback_request=lambda resolved, payload: (_ for _ in ()).throw(
            FallbackBackendUnavailable("fallback failed")
        ),
    )

    for _ in range(10):
        response = client.post("/us/calculate", json={"household": {}})

    assert response.status_code == 503
    assert response.get_json()["code"] == "backend_unavailable"
    assert alerts[-1] == (
        "backend_unavailable",
        {"backend": "cloud_run", "channel": "current"},
    )


def test_gateway_does_not_send_slack_alert_for_modal_request_failure(
    monkeypatch,
):
    alerts = []
    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway."
        "notify_failover_lifecycle_event",
        lambda event, **fields: alerts.append((event, fields)),
    )

    response = _client(
        modal_request=lambda app_name, payload: (_ for _ in ()).throw(
            ModalBackendUnavailable("modal failed")
        ),
    ).post("/us/calculate", json={"household": {}})

    assert response.status_code == 503
    assert alerts == []


def test_gateway_sends_slack_alert_when_probe_opens_modal_circuit(monkeypatch):
    clock = [100.0]
    alerts = []

    def fail_probe(app_name):
        raise ModalBackendUnavailable("modal probe failed")

    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway."
        "notify_failover_lifecycle_event",
        lambda event, **fields: alerts.append((event, fields)),
    )
    client = _client(
        clock=lambda: clock[0],
        modal_health_probe=fail_probe,
        modal_canary_probe=_canary_failure,
        circuit_policy=ModalCircuitPolicy(
            failure_min_count=1,
            failure_rate=1,
            failure_window_seconds=60,
        ),
    )

    response = client.post("/us/calculate", json={"household": {}})

    assert response.status_code == 200
    assert response.headers["X-PolicyEngine-Backend"] == "cloud_run"
    assert alerts == [
        (
            "modal_circuit_opened",
            {"channel": "current", "source": "probe"},
        ),
        (
            "fallback_selected",
            {"reason": "modal_circuit_open", "channel": "current"},
        ),
    ]


def test_gateway_swallows_slack_alert_failure(monkeypatch):
    def fail_notification(event, **fields):
        raise RuntimeError("slack unavailable")

    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway."
        "notify_failover_lifecycle_event",
        fail_notification,
    )
    client = _client(
        modal_request=lambda app_name, payload: (_ for _ in ()).throw(
            ModalBackendUnavailable("modal failed")
        ),
        modal_canary_probe=_canary_failure,
    )

    for _ in range(9):
        client.post("/us/calculate", json={"household": {}})
    response = client.post("/us/calculate", json={"household": {}})

    assert response.status_code == 200
    assert response.headers["X-PolicyEngine-Backend"] == "cloud_run"


def test_app_level_500_does_not_trigger_fallback_or_status_page_check():
    status_checks = []
    fallback_calls = []

    client = _client(
        modal_request=lambda app_name, payload: _json_response(
            {"status": "error"},
            status=500,
        ),
        fallback_request=lambda resolved, payload: (
            fallback_calls.append(resolved.channel)
            or _json_response({"backend": "cloud_run"})
        ),
        modal_status_checker=lambda: status_checks.append("checked") or {},
    )

    response = client.post("/us/calculate", json={"household": {}})

    assert response.status_code == 500
    assert response.headers["X-PolicyEngine-Backend"] == "modal"
    assert response.headers["X-PolicyEngine-Primary-State"] == "healthy"
    assert fallback_calls == []
    assert status_checks == []


def test_forced_cloud_run_app_level_500_returns_response(monkeypatch):
    monkeypatch.setenv("HOUSEHOLD_FAILOVER_FORCE_BACKEND", "cloud_run")

    client = _client(
        fallback_request=lambda resolved, payload: _json_response(
            {"status": "error"},
            status=500,
        ),
    )

    response = client.post("/us/calculate", json={"household": {}})

    assert response.status_code == 500
    assert response.get_json() == {"status": "error"}
    assert response.headers["X-PolicyEngine-Backend"] == "cloud_run"
    assert response.headers["X-PolicyEngine-Primary-State"] == "healthy"


@pytest.mark.parametrize("forced_backend", ["", "cloud_run"])
def test_gateway_sends_large_worker_results_without_content_length(
    monkeypatch, forced_backend
):
    monkeypatch.setenv("HOUSEHOLD_FAILOVER_FORCE_BACKEND", forced_backend)
    worker_body = b"x" * (STREAMED_RESPONSE_THRESHOLD_BYTES + 1)

    def large_worker_response(*_args):
        return response_from_worker_result(
            {
                "status_code": 200,
                "body": worker_body,
                "headers": [("Content-Type", "application/json")],
            }
        )

    client = _client(
        modal_request=large_worker_response,
        fallback_request=large_worker_response,
    )

    response = client.post("/us/calculate", json={"household": {}})

    assert response.status_code == 200
    assert "Content-Length" not in response.headers
    assert response.headers["X-PolicyEngine-Backend"] == (
        forced_backend or "modal"
    )
    assert response.get_data() == worker_body


def _fallback_dispatch_reply(body):
    return json.dumps(
        encode_dispatch_response(
            {
                "status_code": 200,
                "body": body,
                "headers": [("Content-Type", "application/json")],
            }
        )
    ).encode("utf-8")


def _assert_backend_unavailable(response):
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "10"
    assert response.get_json()["code"] == "backend_unavailable"


@pytest.mark.parametrize(
    ("limit_below_reply_bytes", "expect_rejected"),
    [(0, False), (1, True)],
)
def test_gateway_refuses_fallback_replies_over_size_limit(
    monkeypatch,
    fake_fallback_worker_reply,
    limit_below_reply_bytes,
    expect_rejected,
):
    reply = _fallback_dispatch_reply(b'{"backend":"cloud_run"}')
    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway."
        "FALLBACK_WORKER_REPLY_LIMIT_BYTES",
        len(reply) - limit_below_reply_bytes,
        raising=False,
    )
    fake_fallback_worker_reply(
        lambda amount: reply if amount is None else reply[:amount]
    )
    monkeypatch.setenv("HOUSEHOLD_FAILOVER_FORCE_BACKEND", "cloud_run")
    client = _client(fallback_request=call_cloud_run_worker)

    response = client.post("/us/calculate", json={"household": {}})

    if expect_rejected:
        _assert_backend_unavailable(response)
    else:
        assert response.status_code == 200
        assert response.get_json() == {"backend": "cloud_run"}


def test_gateway_returns_503_for_incomplete_fallback_reply(
    monkeypatch, fake_fallback_worker_reply
):
    def incomplete_read(_amount):
        raise http.client.IncompleteRead(b'{"status_code": 200')

    fake_fallback_worker_reply(incomplete_read)
    monkeypatch.setenv("HOUSEHOLD_FAILOVER_FORCE_BACKEND", "cloud_run")
    client = _client(fallback_request=call_cloud_run_worker)

    response = client.post("/us/calculate", json={"household": {}})

    _assert_backend_unavailable(response)


def test_modal_call_failure_needs_canary_failure_before_fallback():
    status_checks = []

    client = _client(
        modal_health_probe=lambda app_name: None,
        modal_request=lambda app_name, payload: (_ for _ in ()).throw(
            ModalBackendUnavailable("modal failed")
        ),
        modal_status_checker=lambda: status_checks.append("checked") or {},
    )

    for _ in range(9):
        response = client.post("/us/calculate", json={"household": {}})
        assert response.status_code == 503
        assert response.headers["Retry-After"] == "10"

    response = client.post("/us/calculate", json={"household": {}})

    assert response.status_code == 503
    assert response.headers["X-PolicyEngine-Backend"] == "none"
    assert status_checks == ["checked"]


def test_modal_timeout_failures_open_circuit_after_canary_failure():
    status_checks = []

    def timed_out_modal_request(app_name, payload):
        raise ModalBackendUnavailable("Modal operation timed out after 0.01s")

    client = _client(
        modal_request=timed_out_modal_request,
        modal_canary_probe=_canary_failure,
        modal_status_checker=lambda: status_checks.append("checked") or {},
        modal_request_timeout_seconds=0.01,
        modal_probe_timeout_seconds=1,
    )

    for _ in range(9):
        response = client.post("/us/calculate", json={"household": {}})
        assert response.status_code == 503
        assert response.headers["Retry-After"] == "10"

    response = client.post("/us/calculate", json={"household": {}})

    assert response.status_code == 200
    assert response.get_json() == {"backend": "cloud_run"}
    assert response.headers["X-PolicyEngine-Backend"] == "cloud_run"
    assert response.headers["X-PolicyEngine-Primary-State"] == "unhealthy"
    assert status_checks == ["checked"]


def test_run_modal_operation_converts_timeout_to_modal_unavailable():
    release = threading.Event()

    try:
        with pytest.raises(ModalBackendUnavailable, match="timed out"):
            _run_modal_operation(
                lambda: release.wait(timeout=1),
                timeout_seconds=0.001,
            )
    finally:
        release.set()


def test_run_modal_operation_preserves_observability_context():
    runtime = ObservabilityRuntime(
        ObservabilityConfig(
            service_name="policyengine-household-api",
            service_role="test_gateway",
        )
    )
    context = RequestObservabilityContext(
        config=runtime.config,
        request_id="request-1",
        method="POST",
        route="/<path:path>",
        path="/uk/calculate",
        endpoint="route_request",
        query_keys=[],
        content_length_bytes=None,
        inbound={},
    )
    runtime.begin_request(context)

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            result = _run_modal_operation(
                lambda: (
                    runtime.current_context() is context,
                    runtime.current_operation().name,
                    runtime.current_operation().flavor,
                ),
                timeout_seconds=1,
                executor=executor,
                semaphore=threading.BoundedSemaphore(1),
            )
    finally:
        runtime.teardown_request(None)

    assert result == (True, "/<path:path>", "http")


def test_modal_request_timeout_is_separate_from_probe_timeout():
    release = threading.Event()

    def slow_modal_request(app_name, payload):
        release.wait(timeout=0.02)
        return _json_response({"backend": "modal"})

    response = _client(
        modal_request=slow_modal_request,
        modal_request_timeout_seconds=1,
        modal_probe_timeout_seconds=0.001,
    ).post("/us/calculate", json={"household": {}})

    assert response.status_code == 200
    assert response.get_json() == {"backend": "modal"}
    assert response.headers["X-PolicyEngine-Backend"] == "modal"


def test_both_backends_unavailable_returns_retry_after():
    client = _client(
        modal_request=lambda app_name, payload: (_ for _ in ()).throw(
            ModalBackendUnavailable("modal failed")
        ),
        modal_canary_probe=_canary_failure,
        fallback_request=lambda resolved, payload: (_ for _ in ()).throw(
            FallbackBackendUnavailable("fallback failed")
        ),
    )

    for _ in range(10):
        response = client.post("/us/calculate", json={"household": {}})

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "10"
    assert response.get_json()["code"] == "backend_unavailable"
    assert response.headers["X-PolicyEngine-Backend"] == "none"


def test_manifest_unavailable_returns_retry_after():
    def unavailable_manifest():
        raise FailoverManifestError("manifest could not be loaded")

    client = create_gateway_app(
        manifest_loader=unavailable_manifest,
        modal_request=lambda app_name, payload: _json_response(
            {"backend": "modal"}
        ),
        modal_health_probe=lambda app_name: None,
        fallback_request=lambda resolved, payload: _json_response(
            {"backend": "cloud_run"}
        ),
        modal_status_checker=lambda: {},
        fallback_warmup=lambda resolved: None,
    ).test_client()

    response = client.post("/us/calculate", json={"household": {}})

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "10"
    assert response.get_json()["code"] == "gateway_unavailable"
    assert response.headers.get("X-PolicyEngine-Backend") is None


def test_gcs_manifest_loader_wraps_read_errors():
    loader = GcsFailoverManifestLoader(bucket_name="")

    with pytest.raises(FailoverManifestReadError, match="Could not read"):
        loader()


def test_cloud_run_worker_auth_failure_is_fallback_unavailable(monkeypatch):
    def fail_auth(audience):
        raise ValueError("token unavailable")

    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway._cloud_run_auth_header",
        fail_auth,
    )

    with pytest.raises(FallbackBackendUnavailable, match="token unavailable"):
        call_cloud_run_worker(
            _resolved_channel(),
            {
                "method": "GET",
                "path": "/liveness_check",
                "query_string": "",
                "headers": {},
                "body": b"",
            },
        )


def test_cloud_run_worker_timeout_uses_env(monkeypatch):
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, amount=None):
            return json.dumps(
                encode_dispatch_response(
                    {
                        "status_code": 200,
                        "body": b'{"backend":"cloud_run"}',
                        "headers": [("Content-Type", "application/json")],
                    }
                )
            ).encode("utf-8")

    def fake_urlopen(request, timeout):
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setenv("HOUSEHOLD_FAILOVER_DISABLE_CLOUD_RUN_AUTH", "1")
    monkeypatch.setenv(
        "HOUSEHOLD_FAILOVER_CLOUD_RUN_WORKER_TIMEOUT_SECONDS",
        "900",
    )
    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway.urllib_request.urlopen",
        fake_urlopen,
    )

    response = call_cloud_run_worker(
        _resolved_channel(),
        {
            "method": "GET",
            "path": "/liveness_check",
            "query_string": "",
            "headers": {},
            "body": b"",
        },
    )

    assert response.status_code == 200
    assert captured["timeout"] == 900


def test_cloud_run_worker_returns_dispatched_500_response(monkeypatch):
    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, amount=None):
            return json.dumps(
                encode_dispatch_response(
                    {
                        "status_code": 500,
                        "body": b'{"status":"error"}',
                        "headers": [("Content-Type", "application/json")],
                    }
                )
            ).encode("utf-8")

    def fake_urlopen(request, timeout):
        return FakeResponse()

    monkeypatch.setenv("HOUSEHOLD_FAILOVER_DISABLE_CLOUD_RUN_AUTH", "1")
    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway.urllib_request.urlopen",
        fake_urlopen,
    )

    response = call_cloud_run_worker(
        _resolved_channel(),
        {
            "method": "POST",
            "path": "/us/calculate",
            "query_string": "",
            "headers": {},
            "body": b"{}",
        },
    )

    assert response.status_code == 500
    assert response.get_data(as_text=True) == '{"status":"error"}'


def test_cloud_run_worker_warmup_swallows_auth_failure(monkeypatch):
    def fail_auth(audience):
        raise ValueError("token unavailable")

    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway._cloud_run_auth_header",
        fail_auth,
    )

    warm_cloud_run_worker(_resolved_channel())


def test_probe_modal_worker_uses_liveness_dispatch(monkeypatch):
    worker = FakeWorkerDispatch(
        results=[{"status_code": 200, "body": b"OK", "headers": []}],
        expected_app_name="modal-current",
    )
    install_fake_modal(monkeypatch, worker)

    probe_modal_worker("modal-current")

    assert worker.received_payloads == [
        {
            "method": "GET",
            "path": "/liveness_check",
            "query_string": "",
            "headers": {},
            "body": b"",
        }
    ]


def test_probe_modal_worker_liveness_supports_legacy_function(monkeypatch):
    worker = FakeWorkerDispatch(
        results=[{"status_code": 200, "body": b"OK", "headers": []}],
        expected_app_name="modal-current",
        cls_lookup_error=FakeModalNotFoundError("no class"),
    )
    install_fake_modal(monkeypatch, worker)

    probe_modal_worker("modal-current")

    assert worker.received_payloads[0]["path"] == "/liveness_check"


def test_probe_modal_canary_uses_configured_modal_app(monkeypatch):
    worker = FakeWorkerDispatch(
        canary_results=[{"ok": True}],
        canary_app_name="custom-canary",
        canary_function_name="custom_ping",
        expected_environment_name="testing",
    )
    monkeypatch.setenv("MODAL_ENVIRONMENT", "testing")
    monkeypatch.setenv("HOUSEHOLD_MODAL_CANARY_APP_NAME", "custom-canary")
    monkeypatch.setenv(
        "HOUSEHOLD_FAILOVER_MODAL_CANARY_FUNCTION_NAME",
        "custom_ping",
    )
    install_fake_modal(monkeypatch, worker)

    probe_modal_canary()

    assert worker.canary_calls == 1
    assert worker.lookup_calls == [
        ("Function", "custom-canary", "custom_ping", "testing")
    ]


def test_unknown_exact_package_version_returns_unprocessable_entity():
    response = _client().post(
        "/us/calculate",
        json={"version": "9.9.9", "household": {}},
    )

    assert response.status_code == 422
    assert "Retry-After" not in response.headers
    assert response.get_json() == {
        "status": "error",
        "code": "unsupported_version",
        "message": (
            "No active failover channel serves `us` package version `9.9.9`"
        ),
        "requested_version": "9.9.9",
        "country_id": "us",
        "available_versions": {"current": "1.0.0", "frontier": "2.0.0"},
    }


def test_inactive_exact_package_version_returns_unprocessable_entity():
    response = _client().post(
        "/us/calculate",
        json={"version": "0.9.0", "household": {}},
    )

    assert response.status_code == 422
    assert "Retry-After" not in response.headers
    assert response.get_json() == {
        "status": "error",
        "code": "unsupported_version",
        "message": (
            "No active failover channel serves `us` package version `0.9.0`"
        ),
        "requested_version": "0.9.0",
        "country_id": "us",
        "available_versions": {"current": "1.0.0", "frontier": "2.0.0"},
    }


def test_non_string_version_stays_bad_request():
    response = _client().post(
        "/us/calculate",
        json={"version": 123, "household": {}},
    )

    assert response.status_code == 400
    assert "Retry-After" not in response.headers
    assert response.get_json()["status"] == "error"


def test_forced_cloud_run_failure_returns_retry_after(monkeypatch):
    monkeypatch.setenv("HOUSEHOLD_FAILOVER_FORCE_BACKEND", "cloud_run")

    response = _client(
        fallback_request=lambda resolved, payload: (_ for _ in ()).throw(
            FallbackBackendUnavailable("fallback failed")
        )
    ).post("/us/calculate", json={"household": {}})

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "10"
    assert response.get_json()["code"] == "backend_unavailable"
    assert response.headers["X-PolicyEngine-Backend"] == "none"


def test_forced_modal_does_not_fall_back_after_threshold(monkeypatch):
    monkeypatch.setenv("HOUSEHOLD_FAILOVER_FORCE_BACKEND", "modal")
    fallback_calls = []
    canary_calls = []

    client = _client(
        modal_request=lambda app_name, payload: (_ for _ in ()).throw(
            ModalBackendUnavailable("modal failed")
        ),
        modal_canary_probe=lambda: canary_calls.append("canary"),
        fallback_request=lambda resolved, payload: (
            fallback_calls.append(resolved.channel)
            or _json_response({"backend": "cloud_run"})
        ),
    )

    for _ in range(10):
        response = client.post("/us/calculate", json={"household": {}})

    assert response.status_code == 503
    assert response.headers["X-PolicyEngine-Backend"] == "none"
    assert fallback_calls == []
    assert canary_calls == []


def test_status_page_is_not_checked_for_single_probe_failure():
    status_checks = []

    def fail_probe(app_name):
        raise ModalBackendUnavailable("modal probe failed")

    response = _client(
        modal_health_probe=fail_probe,
        modal_status_checker=lambda: status_checks.append("checked") or {},
    ).post("/us/calculate", json={"household": {}})

    assert response.status_code == 200
    assert response.headers["X-PolicyEngine-Backend"] == "modal"
    assert status_checks == []


def test_status_page_failure_does_not_prevent_canary_confirmed_fallback():
    def fail_status_page():
        raise OSError("status page unavailable")

    client = _client(
        modal_request=lambda app_name, payload: (_ for _ in ()).throw(
            ModalBackendUnavailable("modal failed")
        ),
        modal_canary_probe=_canary_failure,
        modal_status_checker=fail_status_page,
    )

    for _ in range(9):
        response = client.post("/us/calculate", json={"household": {}})
        assert response.status_code == 503

    response = client.post("/us/calculate", json={"household": {}})

    assert response.status_code == 200
    assert response.headers["X-PolicyEngine-Backend"] == "cloud_run"


def test_modal_failure_rate_must_cross_threshold_before_canary_check():
    clock = [100.0]
    policy = ModalCircuitPolicy(
        failure_min_count=10,
        failure_rate=0.5,
        failure_window_seconds=60,
    )
    registry = CircuitRegistry(time_source=lambda: clock[0])

    for _ in range(11):
        registry.record_success("current", policy)
    for _ in range(10):
        should_check = registry.record_failure("current", policy)

    assert should_check is False


def test_open_circuit_recovers_after_repeated_canary_and_worker_successes():
    clock = [100.0]
    modal_calls = []
    canary_calls = []
    registry = CircuitRegistry(time_source=lambda: clock[0])
    open_client = create_gateway_app(
        manifest_loader=_manifest,
        modal_request=lambda app_name, payload: (
            modal_calls.append(app_name)
            or _json_response({"backend": "modal"})
        ),
        modal_health_probe=lambda app_name: None,
        modal_canary_probe=lambda: canary_calls.append("canary"),
        fallback_request=lambda resolved, payload: _json_response(
            {"backend": "cloud_run"}
        ),
        modal_status_checker=lambda: {},
        fallback_warmup=lambda resolved: None,
        circuit_registry=registry,
        circuit_policy=ModalCircuitPolicy(
            failure_min_count=1,
            failure_rate=1,
            failure_window_seconds=60,
            min_open_seconds=60,
            recovery_successes=3,
        ),
    ).test_client()
    registry.open("current")

    response = open_client.post("/us/calculate", json={"household": {}})
    assert response.headers["X-PolicyEngine-Backend"] == "cloud_run"

    clock[0] = 161.0
    for _ in range(2):
        clock[0] += 16
        response = open_client.post("/us/calculate", json={"household": {}})
        assert response.headers["X-PolicyEngine-Backend"] == "cloud_run"

    clock[0] += 16
    response = open_client.post("/us/calculate", json={"household": {}})

    assert response.headers["X-PolicyEngine-Backend"] == "modal"
    assert len(canary_calls) == 3


def test_gateway_sends_slack_alert_when_modal_circuit_recovers(monkeypatch):
    clock = [100.0]
    registry = CircuitRegistry(time_source=lambda: clock[0])
    registry.open("current")
    alerts = []
    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway."
        "notify_failover_lifecycle_event",
        lambda event, **fields: alerts.append((event, fields)),
    )
    client = create_gateway_app(
        manifest_loader=_manifest,
        modal_request=lambda app_name, payload: _json_response(
            {"backend": "modal"}
        ),
        modal_health_probe=lambda app_name: None,
        modal_canary_probe=lambda: None,
        fallback_request=lambda resolved, payload: _json_response(
            {"backend": "cloud_run"}
        ),
        modal_status_checker=lambda: {},
        fallback_warmup=lambda resolved: None,
        circuit_registry=registry,
        circuit_policy=ModalCircuitPolicy(
            min_open_seconds=60,
            recovery_successes=1,
        ),
    ).test_client()

    clock[0] = 200.0
    response = client.post("/us/calculate", json={"household": {}})

    assert response.status_code == 200
    assert response.headers["X-PolicyEngine-Backend"] == "modal"
    assert alerts == [
        ("modal_circuit_recovered", {"channel": "current"}),
    ]


def test_modal_status_summary_keeps_only_relevant_status_fields():
    summary = modal_status_summary(
        {
            "data": {"attributes": {"aggregate_state": "degraded"}},
            "included": [
                {
                    "type": "status_page_resource",
                    "attributes": {
                        "public_name": "CPU functions",
                        "status": "degraded",
                    },
                },
                {
                    "type": "status_page_resource",
                    "attributes": {
                        "public_name": "Storage",
                        "status": "operational",
                    },
                },
                {
                    "type": "status_page_resource",
                    "attributes": {
                        "public_name": "Web endpoints",
                        "status": "downtime",
                    },
                },
            ],
        }
    )

    assert summary == {
        "aggregate_state": "degraded",
        "resources": {
            "CPU functions": "degraded",
            "Web endpoints": "downtime",
        },
    }


def test_exact_package_version_routes_to_matching_channel():
    captured = []

    client = _client(
        modal_request=lambda app_name, payload: (
            captured.append(app_name) or _json_response({"backend": "modal"})
        )
    )

    response = client.post(
        "/us/calculate",
        json={"version": "2.0.0", "household": {}},
    )

    assert response.status_code == 200
    assert captured == ["modal-frontier"]
    assert response.headers["X-PolicyEngine-Route-Channel"] == "frontier"


def test_versions_endpoint_omits_worker_urls_and_matches_modal_schema():
    response = _client().get("/versions")

    assert response.status_code == 200
    assert response.get_json() == {
        "schema_version": 1,
        "current": {
            "app_name": "modal-current",
            "package_versions": {"uk": "2.31.0", "us": "1.0.0"},
        },
        "frontier": {
            "app_name": "modal-frontier",
            "package_versions": {"uk": "2.88.18", "us": "2.0.0"},
        },
    }
    body = response.get_data(as_text=True)
    assert "cloud_run_worker_url" not in body
    assert "run.app" not in body
    assert "retired" not in body


def test_gateway_rejects_request_body_over_limit(monkeypatch):
    monkeypatch.setenv("HOUSEHOLD_FAILOVER_MAX_CONTENT_LENGTH", "1024")

    response = _client().post(
        "/us/calculate",
        data=b"x" * 4096,
        content_type="application/json",
    )

    assert response.status_code == 413


def test_gcs_manifest_loader_serves_last_known_good_on_refresh_error():
    clock = [1000.0]
    calls = []

    def fetch():
        calls.append(1)
        if len(calls) == 1:
            return _manifest()
        raise RuntimeError("gcs unavailable")

    loader = GcsFailoverManifestLoader(
        bucket_name="bucket",
        cache_seconds=30,
        time_source=lambda: clock[0],
        fetch=fetch,
    )

    first = loader()
    assert first["channels"]["current"]["modal_app_name"] == "modal-current"

    clock[0] += 31  # expire the cache so the next call refreshes
    second = loader()
    assert second == first  # stale manifest served instead of raising
    assert len(calls) == 2

    clock[0] += 1  # within the refreshed window: serve cache, no new fetch
    third = loader()
    assert third == first
    assert len(calls) == 2


def test_gcs_manifest_loader_raises_when_no_cached_manifest():
    def fetch():
        raise RuntimeError("gcs unavailable")

    loader = GcsFailoverManifestLoader(bucket_name="bucket", fetch=fetch)

    with pytest.raises(FailoverManifestReadError, match="Could not read"):
        loader()


def test_run_modal_operation_raises_saturated_when_executor_full():
    semaphore = threading.BoundedSemaphore(1)
    assert semaphore.acquire(blocking=False) is True
    try:
        with pytest.raises(ModalExecutorSaturated):
            _run_modal_operation(
                lambda: None,
                timeout_seconds=1,
                semaphore=semaphore,
            )
    finally:
        semaphore.release()


def test_modal_canary_saturation_does_not_confirm_outage(monkeypatch):
    # A fully drained probe executor means the canary cannot run; local
    # saturation must not be treated as confirmation of a Modal outage.
    drained = threading.BoundedSemaphore(1)
    assert drained.acquire(blocking=False) is True
    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway."
        "_MODAL_PROBE_EXECUTOR_SEMAPHORE",
        drained,
    )

    confirmed = _modal_canary_confirms_outage(
        probe_canary=_canary_failure,
        timeout_seconds=1,
    )

    assert confirmed is False


def test_request_executor_saturation_sheds_load_without_opening_circuit():
    fallback_calls = []
    canary_calls = []

    def saturated_modal(app_name, payload):
        raise ModalExecutorSaturated("Modal operation executor is saturated")

    client = _client(
        modal_request=saturated_modal,
        modal_canary_probe=lambda: canary_calls.append("canary"),
        fallback_request=lambda resolved, payload: (
            fallback_calls.append(resolved.channel)
            or _json_response({"backend": "cloud_run"})
        ),
    )

    for _ in range(15):
        response = client.post("/us/calculate", json={"household": {}})
        assert response.status_code == 503
        assert response.headers["X-PolicyEngine-Backend"] == "none"
        assert response.headers["X-PolicyEngine-Primary-State"] == "healthy"

    # Local saturation never records circuit failures, so it neither runs the
    # canary nor trips the breaker into the Cloud Run fallback.
    assert fallback_calls == []
    assert canary_calls == []


def test_recovery_probe_saturation_preserves_recovery_progress(monkeypatch):
    clock = [100.0]
    registry = CircuitRegistry(time_source=lambda: clock[0])
    policy = ModalCircuitPolicy(
        min_open_seconds=60,
        recovery_successes=3,
    )
    registry.open("current")
    registry.record_recovery_success("current", policy)
    assert registry.state("current").recovery_successes == 1

    drained = threading.BoundedSemaphore(1)
    assert drained.acquire(blocking=False) is True
    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway."
        "_MODAL_PROBE_EXECUTOR_SEMAPHORE",
        drained,
    )

    client = create_gateway_app(
        manifest_loader=_manifest,
        modal_request=lambda app_name, payload: _json_response(
            {"backend": "modal"}
        ),
        modal_health_probe=lambda app_name: None,
        modal_canary_probe=lambda: None,
        fallback_request=lambda resolved, payload: _json_response(
            {"backend": "cloud_run"}
        ),
        modal_status_checker=lambda: {},
        fallback_warmup=lambda resolved: None,
        circuit_registry=registry,
        circuit_policy=policy,
    ).test_client()

    clock[0] = 200.0  # past both min_open_seconds and the probe interval
    response = client.post("/us/calculate", json={"household": {}})

    assert response.headers["X-PolicyEngine-Backend"] == "cloud_run"
    # A saturated recovery probe must not reset the recovery streak.
    assert registry.state("current").recovery_successes == 1


def test_call_modal_worker_bounds_dispatch_with_timeout(monkeypatch):
    worker = FakeWorkerDispatch(
        results=[{"status_code": 200, "body": b"OK", "headers": []}],
        expected_app_name="modal-current",
        expected_environment_name="testing",
    )
    monkeypatch.setenv("MODAL_ENVIRONMENT", "testing")
    install_fake_modal(monkeypatch, worker)
    recorded_timeouts = []
    real_call = worker_dispatch.call_modal_function

    def spy_call(function, *args, timeout_seconds=None, **kwargs):
        recorded_timeouts.append(timeout_seconds)
        return real_call(
            function, *args, timeout_seconds=timeout_seconds, **kwargs
        )

    monkeypatch.setattr(worker_dispatch, "call_modal_function", spy_call)

    response = call_modal_worker(
        "modal-current",
        {
            "method": "GET",
            "path": "/liveness_check",
            "query_string": "",
            "headers": {},
            "body": b"",
        },
        timeout_seconds=7.5,
    )

    assert response.status_code == 200
    assert worker.async_calls == 1
    assert recorded_timeouts == [7.5]


def test_probe_modal_worker_bounds_dispatch_with_timeout(monkeypatch):
    worker = FakeWorkerDispatch(
        results=[{"status_code": 200, "body": b"OK", "headers": []}],
        expected_app_name="modal-current",
    )
    install_fake_modal(monkeypatch, worker)
    recorded_timeouts = []
    real_call = worker_dispatch.call_modal_function

    def spy_call(function, *args, timeout_seconds=None, **kwargs):
        recorded_timeouts.append(timeout_seconds)
        return real_call(
            function, *args, timeout_seconds=timeout_seconds, **kwargs
        )

    monkeypatch.setattr(worker_dispatch, "call_modal_function", spy_call)

    probe_modal_worker("modal-current", timeout_seconds=2.5)

    assert worker.async_calls == 1
    assert recorded_timeouts == [2.5]


def test_probe_modal_canary_bounds_dispatch_with_timeout(monkeypatch):
    worker = FakeWorkerDispatch(
        canary_results=[{"ok": True}],
        canary_app_name="policyengine-household-api-canary",
        canary_function_name="ping",
    )
    install_fake_modal(monkeypatch, worker)
    recorded_timeouts = []
    real_call = worker_dispatch.call_modal_function

    def spy_call(function, *args, timeout_seconds=None, **kwargs):
        recorded_timeouts.append(timeout_seconds)
        return real_call(
            function, *args, timeout_seconds=timeout_seconds, **kwargs
        )

    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway.call_modal_function",
        spy_call,
    )

    probe_modal_canary(timeout_seconds=3.0)

    assert worker.canary_calls == 1
    assert worker.async_calls == 1
    assert recorded_timeouts == [3.0]


@pytest.mark.parametrize("resist_cancel", [False, True])
def test_equal_deadlines_release_executor_slot_on_hung_modal_call(
    monkeypatch, resist_cancel
):
    release = threading.Event()
    worker = FakeWorkerDispatch(
        results=[{"status_code": 200, "body": b"OK", "headers": []}],
        hang_remote=True,
        resist_cancel=resist_cancel,
        release_hang_event=release,
    )
    install_fake_modal(monkeypatch, worker)
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    semaphore = threading.BoundedSemaphore(1)

    try:
        # Mirror production by passing the identical deadline to both the
        # outer executor wait and the inner Modal SDK call.
        with pytest.raises(ModalBackendUnavailable):
            _run_modal_operation(
                lambda: call_modal_worker(
                    "modal-current",
                    {
                        "method": "GET",
                        "path": "/liveness_check",
                        "query_string": "",
                        "headers": {},
                        "body": b"",
                    },
                    timeout_seconds=0.05,
                ),
                timeout_seconds=0.05,
                executor=executor,
                semaphore=semaphore,
            )

        assert worker.remote_started.wait(timeout=1.0)
        assert worker.remote_cancelled.wait(timeout=1.0)
        # Even when the outer wait wins the race or the coroutine resists
        # cancellation, the inner hard deadline unblocks the executor thread
        # and returns the semaphore permit within bounded grace.
        assert semaphore.acquire(timeout=1.0) is True
        semaphore.release()
    finally:
        release.set()
        executor.shutdown(wait=True)
        deadline = time.monotonic() + 2.0
        while (
            worker_dispatch.modal_async_abandoned_duration() > 0
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)


def test_gateway_default_callables_forward_configured_deadlines(monkeypatch):
    monkeypatch.setenv("MODAL_ENVIRONMENT", "testing")
    monkeypatch.setenv(
        "HOUSEHOLD_FAILOVER_MODAL_REQUEST_TIMEOUT_SECONDS", "12.5"
    )
    monkeypatch.setenv("HOUSEHOLD_FAILOVER_MODAL_PROBE_TIMEOUT_SECONDS", "3.5")
    monkeypatch.setenv(
        "HOUSEHOLD_FAILOVER_MODAL_CANARY_TIMEOUT_SECONDS", "2.5"
    )
    worker = FakeWorkerDispatch(
        results=[
            {"status_code": 200, "body": b"OK", "headers": []},
            RuntimeError("modal request transport error"),
        ],
        canary_results=[RuntimeError("canary failed")],
        canary_app_name="policyengine-household-api-canary",
        canary_function_name="ping",
        expected_environment_name="testing",
    )
    install_fake_modal(monkeypatch, worker)
    recorded_timeouts = []
    real_call = worker_dispatch.call_modal_function

    def spy_call(function, *args, timeout_seconds=None, **kwargs):
        recorded_timeouts.append(timeout_seconds)
        return real_call(
            function, *args, timeout_seconds=timeout_seconds, **kwargs
        )

    monkeypatch.setattr(worker_dispatch, "call_modal_function", spy_call)
    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway.call_modal_function",
        spy_call,
    )

    clock = [100.0]
    app = create_gateway_app(
        manifest_loader=_manifest,
        fallback_request=lambda resolved, payload: _json_response(
            {"backend": "cloud_run"}
        ),
        modal_status_checker=lambda: {},
        fallback_warmup=lambda resolved: None,
        circuit_registry=CircuitRegistry(time_source=lambda: clock[0]),
        circuit_policy=ModalCircuitPolicy(
            failure_min_count=1,
            failure_rate=0.5,
            failure_window_seconds=60.0,
        ),
    )

    response = app.test_client().post("/us/calculate", json={"household": {}})

    assert response.status_code == 200
    assert response.headers["X-PolicyEngine-Backend"] == "cloud_run"
    # Order: health probe (3.5s) -> request (12.5s) -> canary confirmation (2.5s).
    assert recorded_timeouts == [3.5, 12.5, 2.5]


def test_sustained_request_failures_open_circuit_when_canary_passes(
    monkeypatch,
):
    alerts = []
    warmups = []
    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway."
        "notify_failover_lifecycle_event",
        lambda event, **fields: alerts.append((event, fields)),
    )
    client = _client(
        modal_request=lambda app_name, payload: (_ for _ in ()).throw(
            ModalBackendUnavailable("modal control-plane black-hole")
        ),
        modal_health_probe=lambda app_name: None,
        modal_canary_probe=lambda: None,
        fallback_warmup=lambda resolved: warmups.append(resolved.channel),
        circuit_policy=ModalCircuitPolicy(
            failure_min_count=10,
            unconfirmed_failure_min_count=15,
            failure_rate=0.5,
            failure_window_seconds=60.0,
        ),
    )

    # First 14 request failures stay closed while the canary passes.
    for _ in range(14):
        response = client.post("/us/calculate", json={"household": {}})
        assert response.status_code == 503
        assert response.headers["X-PolicyEngine-Backend"] == "none"
        assert response.headers["X-PolicyEngine-Primary-State"] == "healthy"

    # Crossing unconfirmed_failure_min_count opens the circuit even though
    # the canary stayed healthy.
    response = client.post("/us/calculate", json={"household": {}})
    assert response.status_code == 200
    assert response.get_json() == {"backend": "cloud_run"}
    assert response.headers["X-PolicyEngine-Backend"] == "cloud_run"
    assert response.headers["X-PolicyEngine-Primary-State"] == "unhealthy"
    assert warmups == ["current"]
    assert alerts == [
        (
            "modal_circuit_opened",
            {
                "channel": "current",
                "reason": "sustained_request_failures",
            },
        ),
        (
            "fallback_selected",
            {
                "reason": "modal_request_failures_sustained",
                "channel": "current",
            },
        ),
    ]

    # Subsequent requests route directly to Cloud Run while open.
    follow_up = client.post("/us/calculate", json={"household": {}})
    assert follow_up.status_code == 200
    assert follow_up.headers["X-PolicyEngine-Backend"] == "cloud_run"
    assert follow_up.headers["X-PolicyEngine-Primary-State"] == "unhealthy"


def test_sustained_request_failures_open_circuit_when_probe_executor_saturated(
    monkeypatch,
):
    drained = threading.BoundedSemaphore(1)
    assert drained.acquire(blocking=False) is True
    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway."
        "_MODAL_PROBE_EXECUTOR_SEMAPHORE",
        drained,
    )
    client = _client(
        modal_request=lambda app_name, payload: (_ for _ in ()).throw(
            ModalBackendUnavailable("modal timed out")
        ),
        circuit_policy=ModalCircuitPolicy(
            failure_min_count=2,
            unconfirmed_failure_min_count=4,
            failure_rate=0.5,
            failure_window_seconds=60.0,
        ),
    )

    for _ in range(3):
        response = client.post("/us/calculate", json={"household": {}})
        assert response.status_code == 503

    response = client.post("/us/calculate", json={"household": {}})
    assert response.status_code == 200
    assert response.headers["X-PolicyEngine-Backend"] == "cloud_run"
    assert response.headers["X-PolicyEngine-Primary-State"] == "unhealthy"


def test_probes_stay_healthy_during_transient_saturation_and_cloud_run_fallback():
    clock = [100.0]
    saturated = [True]

    def modal_request(app_name, payload):
        if saturated[0]:
            raise ModalExecutorSaturated("burst saturation")
        raise ModalBackendUnavailable("modal outage")

    client = _client(
        clock=lambda: clock[0],
        modal_request=modal_request,
        modal_canary_probe=_canary_failure,
        circuit_policy=ModalCircuitPolicy(
            failure_min_count=1,
            failure_rate=0.5,
            failure_window_seconds=60.0,
        ),
        readiness_saturation_seconds=30.0,
        liveness_saturation_seconds=120.0,
    )

    # Brief saturation (<30s) keeps both probes healthy and circuit closed.
    response = client.post("/us/calculate", json={"household": {}})
    assert response.status_code == 503
    assert response.headers["X-PolicyEngine-Primary-State"] == "healthy"
    clock[0] = 110.0
    assert client.get("/readiness_check").status_code == 200
    assert client.get("/liveness_check").status_code == 200

    # Once Modal stops saturating and fails over cleanly to Cloud Run, the
    # gateway is serving traffic via fallback so both probes MUST remain 200.
    saturated[0] = False
    fallback_response = client.post("/us/calculate", json={"household": {}})
    assert fallback_response.status_code == 200
    assert fallback_response.headers["X-PolicyEngine-Backend"] == "cloud_run"
    assert (
        fallback_response.headers["X-PolicyEngine-Primary-State"]
        == "unhealthy"
    )
    clock[0] = 300.0
    assert client.get("/readiness_check").status_code == 200
    assert client.get("/liveness_check").status_code == 200


def test_sustained_saturation_fails_readiness_trips_circuit_and_fails_liveness(
    monkeypatch,
):
    clock = [100.0]
    saturated = [True]
    alerts = []
    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway."
        "notify_failover_lifecycle_event",
        lambda event, **fields: alerts.append((event, fields)),
    )

    def modal_request(app_name, payload):
        if saturated[0]:
            raise ModalExecutorSaturated("executor wedged")
        return _json_response({"backend": "modal"})

    client = _client(
        clock=lambda: clock[0],
        modal_request=modal_request,
        readiness_saturation_seconds=30.0,
        liveness_saturation_seconds=120.0,
    )

    # Initial saturation starts the timer without tripping.
    first = client.post("/us/calculate", json={"household": {}})
    assert first.status_code == 503
    assert first.headers["X-PolicyEngine-Primary-State"] == "healthy"

    # Below the readiness window (25s < 30s): probes remain 200.
    clock[0] = 125.0
    assert client.get("/readiness_check").status_code == 200
    assert client.get("/liveness_check").status_code == 200

    # Past readiness threshold (31s >= 30s) but below liveness (120s):
    # /readiness_check returns 503, /liveness_check stays 200, and the next
    # request trips the circuit into Cloud Run fallback.
    clock[0] = 131.0
    readiness = client.get("/readiness_check")
    assert readiness.status_code == 503
    assert readiness.headers["Retry-After"] == "10"
    assert readiness.get_json()["code"] == "gateway_unavailable"
    assert (
        "Modal request executor has been saturated"
        in (readiness.get_json()["message"])
    )
    assert client.get("/liveness_check").status_code == 200

    failover = client.post("/us/calculate", json={"household": {}})
    assert failover.status_code == 200
    assert failover.headers["X-PolicyEngine-Backend"] == "cloud_run"
    assert failover.headers["X-PolicyEngine-Primary-State"] == "unhealthy"
    assert alerts == [
        (
            "modal_circuit_opened",
            {"channel": "current", "reason": "modal_executor_saturated"},
        ),
        (
            "fallback_selected",
            {"reason": "modal_executor_saturated", "channel": "current"},
        ),
    ]

    # Past liveness threshold (121s >= 120s): /liveness_check returns 503 so
    # Cloud Run recycles the wedged container.
    clock[0] = 221.0
    liveness = client.get("/liveness_check")
    assert liveness.status_code == 503
    assert liveness.get_json()["code"] == "gateway_unavailable"
    assert (
        "Modal request executor has been saturated"
        in (liveness.get_json()["message"])
    )


def test_real_semaphore_exhaustion_trips_readiness_and_recovers_on_release(
    monkeypatch,
):
    clock = [100.0]
    drained = threading.BoundedSemaphore(1)
    assert drained.acquire(blocking=False) is True
    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway."
        "_MODAL_EXECUTOR_SEMAPHORE",
        drained,
    )
    client = _client(
        clock=lambda: clock[0],
        readiness_saturation_seconds=30.0,
        liveness_saturation_seconds=120.0,
    )

    try:
        response = client.post("/us/calculate", json={"household": {}})
        assert response.status_code == 503
        clock[0] = 135.0
        assert client.get("/readiness_check").status_code == 503
        assert client.get("/liveness_check").status_code == 200
    finally:
        drained.release()

    # Once a permit frees and a Modal call completes, saturation clears and
    # readiness immediately recovers.
    recovered = client.post("/us/calculate", json={"household": {}})
    assert recovered.status_code == 200
    assert recovered.headers["X-PolicyEngine-Backend"] == "modal"
    assert client.get("/readiness_check").status_code == 200
    assert client.get("/liveness_check").status_code == 200


def test_abandoned_async_tasks_fail_readiness_and_liveness_after_thresholds(
    monkeypatch,
):
    abandoned_seconds = [0.0]
    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway."
        "modal_async_abandoned_duration",
        lambda: abandoned_seconds[0],
    )
    client = _client(
        readiness_saturation_seconds=30.0,
        liveness_saturation_seconds=120.0,
    )

    assert client.get("/readiness_check").status_code == 200
    assert client.get("/liveness_check").status_code == 200

    abandoned_seconds[0] = 35.0
    readiness = client.get("/readiness_check")
    assert readiness.status_code == 503
    assert "abandoned tasks" in readiness.get_json()["message"]
    assert client.get("/liveness_check").status_code == 200

    abandoned_seconds[0] = 125.0
    liveness = client.get("/liveness_check")
    assert liveness.status_code == 503
    assert "abandoned tasks" in liveness.get_json()["message"]

    abandoned_seconds[0] = 0.0
    assert client.get("/readiness_check").status_code == 200
    assert client.get("/liveness_check").status_code == 200


def test_default_policy_tier2_trips_on_90s_timeout_waves_with_healthy_probes():
    clock = [1000.0]
    client = _client(
        clock=lambda: clock[0],
        modal_request=lambda app_name, payload: (_ for _ in ()).throw(
            ModalBackendUnavailable("Modal operation timed out after 90s")
        ),
        modal_health_probe=lambda app_name: None,
        modal_canary_probe=lambda: None,
        # Production defaults: ModalCircuitPolicy() with no overrides.
        circuit_policy=ModalCircuitPolicy(),
    )

    # Wave 1: 12 timeouts complete at t=1090s (below 15).
    clock[0] = 1090.0
    for _ in range(12):
        resp = client.post("/us/calculate", json={"household": {}})
        assert resp.status_code == 503
        assert resp.headers["X-PolicyEngine-Primary-State"] == "healthy"

    # Wave 2: 90 seconds later (t=1180s), within the 300s Tier 2 window.
    # Healthy probes ran in between, yet request-only failures cross 15 and
    # open the circuit cleanly on production defaults.
    clock[0] = 1180.0
    for _ in range(2):
        resp = client.post("/us/calculate", json={"household": {}})
        assert resp.status_code == 503

    tripped = client.post("/us/calculate", json={"household": {}})
    assert tripped.status_code == 200
    assert tripped.headers["X-PolicyEngine-Backend"] == "cloud_run"
    assert tripped.headers["X-PolicyEngine-Primary-State"] == "unhealthy"


def test_default_policy_tier2_trips_on_low_traffic_overnight_blackhole():
    clock = [1000.0]
    failing = [False]

    def modal_request(app_name, payload):
        if failing[0]:
            raise ModalBackendUnavailable(
                "Modal operation timed out after 90s"
            )
        return _json_response({"backend": "modal"})

    client = _client(
        clock=lambda: clock[0],
        modal_request=modal_request,
        modal_health_probe=lambda app_name: None,
        modal_canary_probe=lambda: None,
        circuit_policy=ModalCircuitPolicy(),
    )

    # A healthy pre-outage request at t=1000 must NOT suppress the sustained
    # consecutive-failure suffix when a black-hole starts 10s later.
    ok = client.post("/us/calculate", json={"household": {}})
    assert ok.status_code == 200
    assert ok.headers["X-PolicyEngine-Backend"] == "modal"

    failing[0] = True
    # 1 request every 95 seconds (too slow to ever hit 10 failures in 60s),
    # with healthy probes every 15s: 3 consecutive request failures spanning
    # >= 180s after the last success must open the circuit on schedule.
    clock[0] = 1010.0
    r1 = client.post("/us/calculate", json={"household": {}})
    assert r1.status_code == 503
    clock[0] = 1105.0
    r2 = client.post("/us/calculate", json={"household": {}})
    assert r2.status_code == 503
    clock[0] = 1200.0
    r3 = client.post("/us/calculate", json={"household": {}})
    assert r3.status_code == 200
    assert r3.headers["X-PolicyEngine-Backend"] == "cloud_run"
    assert r3.headers["X-PolicyEngine-Primary-State"] == "unhealthy"


def test_tier2_sustained_failures_trip_when_sustained_exceeds_unconfirmed_window():
    # Simulate a monotonic clock that advances slightly between record_failure()
    # and unconfirmed_threshold_reached() when sustained_failure_seconds >
    # unconfirmed_failure_window_seconds.
    now = [1000.0]

    def ticking_clock() -> float:
        now[0] += 0.01
        return now[0]

    policy = ModalCircuitPolicy(
        failure_min_count=10,
        unconfirmed_failure_min_count=15,
        unconfirmed_failure_window_seconds=60.0,
        sustained_failure_seconds=180.0,
        sustained_failure_min_count=3,
    )
    registry = CircuitRegistry(time_source=ticking_clock)

    registry.record_failure("current", policy)
    assert registry.unconfirmed_threshold_reached("current", policy) is False

    now[0] = 1095.0
    registry.record_failure("current", policy)
    assert registry.unconfirmed_threshold_reached("current", policy) is False

    now[0] = 1190.0
    registry.record_failure("current", policy)
    assert registry.unconfirmed_threshold_reached("current", policy) is True

    # Ancient isolated blips farther apart than 2 * sustained_failure_seconds
    # still expire out of the retention window and must not trip Tier 2.
    stale_registry = CircuitRegistry(time_source=ticking_clock)
    now[0] = 2000.0
    stale_registry.record_failure("current", policy)
    now[0] = 2370.0
    stale_registry.record_failure("current", policy)
    now[0] = 2740.0
    stale_registry.record_failure("current", policy)
    assert (
        stale_registry.unconfirmed_threshold_reached("current", policy)
        is False
    )


def test_tier2_tracks_request_only_history_excluding_health_probes():
    clock = [100.0]
    client = _client(
        clock=lambda: clock[0],
        modal_request=lambda app_name, payload: (_ for _ in ()).throw(
            ModalBackendUnavailable("modal request failed")
        ),
        modal_health_probe=lambda app_name: (_ for _ in ()).throw(
            ModalBackendUnavailable("modal probe failed")
        ),
        modal_canary_probe=lambda: None,
        circuit_policy=ModalCircuitPolicy(
            failure_min_count=2,
            unconfirmed_failure_min_count=5,
            unconfirmed_failure_window_seconds=300.0,
            sustained_failure_seconds=600.0,
            failure_rate=0.5,
        ),
    )

    # 2 probe failures + 4 request failures = 6 combined failures, but only 4
    # request-only failures (< 5), so Tier 2 must NOT trip on probe failures.
    for step in range(4):
        clock[0] += 16.0 if step < 2 else 1.0
        resp = client.post("/us/calculate", json={"household": {}})
        assert resp.status_code == 503
        assert resp.headers["X-PolicyEngine-Primary-State"] == "healthy"

    # The 5th request failure crosses the request-only Tier 2 threshold.
    resp = client.post("/us/calculate", json={"household": {}})
    assert resp.status_code == 200
    assert resp.headers["X-PolicyEngine-Backend"] == "cloud_run"
    assert resp.headers["X-PolicyEngine-Primary-State"] == "unhealthy"


def test_concurrent_tier2_failures_both_fall_back_with_single_open_alert(
    monkeypatch,
):
    alerts = []
    warmups = []
    canary_barrier = threading.Barrier(2, timeout=5.0)

    def synchronized_canary():
        canary_barrier.wait()

    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway."
        "notify_failover_lifecycle_event",
        lambda event, **fields: alerts.append((event, fields)),
    )
    app = create_gateway_app(
        manifest_loader=_manifest,
        modal_request=lambda app_name, payload: (_ for _ in ()).throw(
            ModalBackendUnavailable("modal request failed")
        ),
        modal_health_probe=lambda app_name: None,
        modal_canary_probe=synchronized_canary,
        fallback_request=lambda resolved, payload: _json_response(
            {"backend": "cloud_run"}
        ),
        modal_status_checker=lambda: {},
        fallback_warmup=lambda resolved: warmups.append(resolved.channel),
        circuit_registry=CircuitRegistry(),
        circuit_policy=ModalCircuitPolicy(
            failure_min_count=1,
            unconfirmed_failure_min_count=2,
            failure_rate=0.5,
        ),
    )

    # First request fails with no concurrency (canary is bypassed if we use
    # failure_min_count=2, unconfirmed_failure_min_count=2): instead set
    # barrier only for requests 2 and 3.
    call_count = [0]
    call_lock = threading.Lock()

    def barrier_after_first_canary():
        with call_lock:
            call_count[0] += 1
            n = call_count[0]
        if n >= 2:
            canary_barrier.wait()

    app = create_gateway_app(
        manifest_loader=_manifest,
        modal_request=lambda app_name, payload: (_ for _ in ()).throw(
            ModalBackendUnavailable("modal request failed")
        ),
        modal_health_probe=lambda app_name: None,
        modal_canary_probe=barrier_after_first_canary,
        fallback_request=lambda resolved, payload: _json_response(
            {"backend": "cloud_run"}
        ),
        modal_status_checker=lambda: {},
        fallback_warmup=lambda resolved: warmups.append(resolved.channel),
        circuit_registry=CircuitRegistry(),
        circuit_policy=ModalCircuitPolicy(
            failure_min_count=1,
            unconfirmed_failure_min_count=2,
            failure_rate=0.5,
        ),
    )

    first = app.test_client().post("/us/calculate", json={"household": {}})
    assert first.status_code == 503

    def send():
        return app.test_client().post("/us/calculate", json={"household": {}})

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(send)
        f2 = pool.submit(send)
        r1, r2 = f1.result(timeout=5.0), f2.result(timeout=5.0)

    # Both concurrent racers must succeed on Cloud Run; neither may return 503
    # with primary_state=unhealthy, and only one opening alert/warmup fires.
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r1.headers["X-PolicyEngine-Backend"] == "cloud_run"
    assert r2.headers["X-PolicyEngine-Backend"] == "cloud_run"
    assert warmups == ["current"]
    open_alerts = [a for a in alerts if a[0] == "modal_circuit_opened"]
    assert len(open_alerts) == 1


def test_executor_monitor_serialized_against_rejection_release_interleaving():
    clock = [100.0]
    sem = threading.BoundedSemaphore(1)
    monitor = _ExecutorMonitor(capacity=1, time_source=lambda: clock[0])

    assert monitor.try_acquire(sem) is True
    assert monitor.try_acquire(sem) is False
    clock[0] = 110.0
    assert monitor.saturation_duration(sem) == 10.0

    # Release under the shared lock must immediately clear saturation even
    # after a prior rejection, leaving zero stale timer on an empty executor.
    monitor.release(sem, saturated=False)
    clock[0] = 250.0
    assert monitor.in_flight() == 0
    assert monitor.is_saturated(sem) is False
    assert monitor.saturation_duration(sem) == 0.0


def test_recovery_waits_for_request_executor_and_avoids_false_slack_alert(
    monkeypatch,
):
    clock = [100.0]
    sent_payloads = []

    class _FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    def _fake_urlopen(req, timeout):
        sent_payloads.append(json.loads(req.data.decode("utf-8")))
        return _FakeResp()

    class _InlineExecutor:
        def submit(self, fn, *args, **kwargs):
            fn(*args, **kwargs)
            fut: concurrent.futures.Future[None] = concurrent.futures.Future()
            fut.set_result(None)
            return fut

    notifier = SlackFailoverNotifier(
        executor=_InlineExecutor(),
        urlopen=_fake_urlopen,
        time_source=lambda: clock[0],
    )
    monkeypatch.setenv(
        "HOUSEHOLD_FAILOVER_SLACK_WEBHOOK_URL",
        "https://hooks.slack.test/services/T00/B00/XXX",
    )
    monkeypatch.setenv("HOUSEHOLD_FAILOVER_SLACK_COOLDOWN_SECONDS", "300")
    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway."
        "notify_failover_lifecycle_event",
        notifier.notify,
    )

    drained = threading.BoundedSemaphore(1)
    assert drained.acquire(blocking=False) is True
    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway."
        "_MODAL_EXECUTOR_SEMAPHORE",
        drained,
    )
    client = _client(
        clock=lambda: clock[0],
        circuit_policy=ModalCircuitPolicy(
            min_open_seconds=60.0,
            recovery_successes=3,
        ),
        readiness_saturation_seconds=30.0,
        liveness_saturation_seconds=120.0,
    )

    try:
        assert (
            client.post("/us/calculate", json={"household": {}}).status_code
            == 503
        )
        clock[0] = 135.0
        opened = client.post("/us/calculate", json={"household": {}})
        assert opened.status_code == 200
        assert opened.headers["X-PolicyEngine-Backend"] == "cloud_run"

        # Advance well past min_open_seconds and run 4 requests while the
        # request semaphore is STILL exhausted: recovery must NOT close the
        # circuit or emit a false "Modal circuit recovered" Slack alert.
        for step in range(4):
            clock[0] = 220.0 + step * 20.0
            resp = client.post("/us/calculate", json={"household": {}})
            assert resp.status_code == 200
            assert resp.headers["X-PolicyEngine-Backend"] == "cloud_run"
            assert resp.headers["X-PolicyEngine-Primary-State"] == "unhealthy"

        titles = [p["text"] for p in sent_payloads]
        assert "Household API failover: Modal circuit recovered" not in titles
    finally:
        drained.release()

    # Once request permits recover, 3 consecutive probe rounds close the
    # circuit and send the genuine recovery alert.
    for step in range(3):
        clock[0] = 350.0 + step * 20.0
        resp = client.post("/us/calculate", json={"household": {}})
    assert resp.headers["X-PolicyEngine-Backend"] == "modal"
    assert resp.headers["X-PolicyEngine-Primary-State"] == "healthy"
    assert any("Modal circuit recovered" in p["text"] for p in sent_payloads)


def test_peer_health_store_aggregates_asymmetric_worker_wedge(tmp_path):
    clock = [1000.0]
    alive_pids = {101, 102}
    store_a = _PeerHealthStore(
        tmp_path,
        pid=101,
        wall_clock=lambda: clock[0],
        is_pid_alive=lambda pid: pid in alive_pids,
    )
    store_b = _PeerHealthStore(
        tmp_path,
        pid=102,
        wall_clock=lambda: clock[0],
        is_pid_alive=lambda pid: pid in alive_pids,
    )

    saturated_a = [True]
    app_a = create_gateway_app(
        manifest_loader=_manifest,
        modal_request=lambda app_name, payload: (
            (_ for _ in ()).throw(ModalExecutorSaturated("wedged"))
            if saturated_a[0]
            else _json_response({"backend": "modal"})
        ),
        modal_health_probe=lambda app_name: None,
        modal_canary_probe=lambda: None,
        fallback_request=lambda resolved, payload: _json_response(
            {"backend": "cloud_run"}
        ),
        modal_status_checker=lambda: {},
        fallback_warmup=lambda resolved: None,
        circuit_registry=CircuitRegistry(time_source=lambda: clock[0]),
        readiness_saturation_seconds=30.0,
        liveness_saturation_seconds=120.0,
        peer_health_store=store_a,
    )
    app_b = create_gateway_app(
        manifest_loader=_manifest,
        modal_request=lambda app_name, payload: _json_response(
            {"backend": "modal"}
        ),
        modal_health_probe=lambda app_name: None,
        modal_canary_probe=lambda: None,
        fallback_request=lambda resolved, payload: _json_response(
            {"backend": "cloud_run"}
        ),
        modal_status_checker=lambda: {},
        fallback_warmup=lambda resolved: None,
        circuit_registry=CircuitRegistry(time_source=lambda: clock[0]),
        readiness_saturation_seconds=30.0,
        liveness_saturation_seconds=120.0,
        peer_health_store=store_b,
    )
    client_a = app_a.test_client()
    client_b = app_b.test_client()

    # Worker A wedges at t=1000; Worker B stays locally idle and healthy.
    assert (
        client_a.post("/us/calculate", json={"household": {}}).status_code
        == 503
    )
    clock[0] = 1035.0
    # Even when probes hit healthy Worker B, it reports 503 readiness consistently.
    assert client_b.get("/readiness_check").status_code == 503
    assert client_b.get("/liveness_check").status_code == 200

    clock[0] = 1125.0
    assert client_b.get("/liveness_check").status_code == 503

    # Once Worker A dies (e.g. recycled), Worker B ignores its stale state.
    alive_pids.remove(101)
    assert client_b.get("/readiness_check").status_code == 200
    assert client_b.get("/liveness_check").status_code == 200


def test_liveness_check_responds_while_32_client_slots_are_busy():
    release_clients = threading.Event()
    entered_count = [0]
    all_32_entered = threading.Event()
    count_lock = threading.Lock()

    def slow_fallback(resolved, payload):
        with count_lock:
            entered_count[0] += 1
            if entered_count[0] == 32:
                all_32_entered.set()
        release_clients.wait(timeout=5.0)
        return _json_response({"backend": "cloud_run"})

    app = create_gateway_app(
        manifest_loader=_manifest,
        modal_request=lambda app_name, payload: _json_response(
            {"backend": "modal"}
        ),
        modal_health_probe=lambda app_name: None,
        modal_canary_probe=lambda: None,
        fallback_request=slow_fallback,
        modal_status_checker=lambda: {},
        fallback_warmup=lambda resolved: None,
    )
    # Simulate Gunicorn with WEB_THREADS=40 (32 client slots + 8 probe slots).
    from werkzeug.serving import make_server

    server = make_server("127.0.0.1", 0, app, threaded=True)
    port = server.server_port
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    from urllib import request as urlreq

    def _call_calc():
        req = urlreq.Request(
            f"http://127.0.0.1:{port}/us/calculate",
            data=b'{"household": {}}',
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlreq.urlopen(req, timeout=5.0) as resp:
            return resp.status

    try:
        # Force fallback via env so all 32 client requests occupy HTTP threads
        # inside slow_fallback.
        import os

        prev = os.environ.get("HOUSEHOLD_FAILOVER_FORCE_BACKEND")
        os.environ["HOUSEHOLD_FAILOVER_FORCE_BACKEND"] = "cloud_run"
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=40) as pool:
                client_futs = [pool.submit(_call_calc) for _ in range(32)]
                assert all_32_entered.wait(timeout=5.0)
                with urlreq.urlopen(
                    f"http://127.0.0.1:{port}/liveness_check",
                    timeout=1.0,
                ) as probe_resp:
                    assert probe_resp.status == 200
                release_clients.set()
                assert all(f.result(timeout=5.0) == 200 for f in client_futs)
        finally:
            if prev is None:
                os.environ.pop("HOUSEHOLD_FAILOVER_FORCE_BACKEND", None)
            else:
                os.environ["HOUSEHOLD_FAILOVER_FORCE_BACKEND"] = prev
    finally:
        release_clients.set()
        server.shutdown()
        server.server_close()


def test_liveness_saturation_clamped_above_request_timeout_and_rejects_nonfinite(
    monkeypatch,
):
    clock = [100.0]
    monkeypatch.setenv(
        "HOUSEHOLD_FAILOVER_MODAL_REQUEST_TIMEOUT_SECONDS", "240"
    )
    monkeypatch.setenv("HOUSEHOLD_FAILOVER_LIVENESS_SATURATION_SECONDS", "120")
    monkeypatch.setenv(
        "HOUSEHOLD_FAILOVER_READINESS_SATURATION_SECONDS", "nan"
    )
    client = _client(
        clock=lambda: clock[0],
        modal_request=lambda app_name, payload: (_ for _ in ()).throw(
            ModalExecutorSaturated("wedged")
        ),
    )

    assert (
        client.post("/us/calculate", json={"household": {}}).status_code == 503
    )
    # Nonfinite readiness env falls back to default 30s (healthy at 20s, 503 at 35s).
    clock[0] = 120.0
    assert client.get("/readiness_check").status_code == 200
    clock[0] = 135.0
    assert client.get("/readiness_check").status_code == 503
    # Explicit 120s liveness env is clamped above request_timeout (240s) + 1s
    # grace = 241s, so liveness stays 200 at 200s and fails at 245s.
    clock[0] = 300.0
    assert client.get("/liveness_check").status_code == 200
    clock[0] = 345.0
    assert client.get("/liveness_check").status_code == 503

    with pytest.raises(ValueError, match="finite"):
        create_gateway_app(
            manifest_loader=_manifest,
            readiness_saturation_seconds=float("inf"),
        )


def test_sparse_isolated_blips_hours_apart_do_not_trip_sustained_tier2():
    clock = [1000.0]
    client = _client(
        clock=lambda: clock[0],
        modal_request=lambda app_name, payload: (_ for _ in ()).throw(
            ModalBackendUnavailable("isolated transient blip")
        ),
        modal_health_probe=lambda app_name: None,
        modal_canary_probe=lambda: None,
        circuit_policy=ModalCircuitPolicy(),
    )

    # Three isolated transient errors separated by 12 hours must expire out of
    # the 300s Tier 2 window instead of accumulating into a false failover.
    for hour_offset in (0.0, 12 * 3600.0, 24 * 3600.0):
        clock[0] = 1000.0 + hour_offset
        resp = client.post("/us/calculate", json={"household": {}})
        assert resp.status_code == 503
        assert resp.headers["X-PolicyEngine-Backend"] == "none"
        assert resp.headers["X-PolicyEngine-Primary-State"] == "healthy"


def test_full_capacity_without_rejection_is_not_marked_saturated():
    clock = [100.0]
    sem = threading.BoundedSemaphore(1)
    monitor = _ExecutorMonitor(capacity=1, time_source=lambda: clock[0])

    # Reaching full capacity legitimately with zero rejected requests must not
    # start the saturation timer.
    assert monitor.try_acquire(sem) is True
    clock[0] = 145.0
    assert monitor.saturation_duration(sem) == 0.0
    monitor.release(sem, saturated=False)


def test_peer_health_publishes_and_clears_abandonment_transitions(
    monkeypatch, tmp_path
):
    clock = [1000.0]
    runner = worker_dispatch._ModalAsyncRunner(time_source=lambda: clock[0])
    monkeypatch.setattr(worker_dispatch, "_MODAL_ASYNC_RUNNER", runner)
    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway."
        "modal_async_abandoned_elapsed",
        runner.abandoned_elapsed,
    )
    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway."
        "modal_async_abandoned_duration",
        runner.abandoned_duration,
    )
    monkeypatch.setattr(
        "policyengine_household_failover.cloud_run_gateway."
        "register_modal_abandonment_listener",
        runner.add_abandoned_listener,
    )
    alive_pids = {201, 202}
    store_a = _PeerHealthStore(
        tmp_path,
        pid=201,
        wall_clock=lambda: clock[0],
        is_pid_alive=lambda pid: pid in alive_pids,
    )
    store_b = _PeerHealthStore(
        tmp_path,
        pid=202,
        wall_clock=lambda: clock[0],
        is_pid_alive=lambda pid: pid in alive_pids,
    )
    release = threading.Event()
    worker = FakeWorkerDispatch(
        results=[{"status_code": 200, "body": b"OK", "headers": []}],
        hang_remote=True,
        resist_cancel=True,
        release_hang_event=release,
    )
    install_fake_modal(monkeypatch, worker)

    app_a = create_gateway_app(
        manifest_loader=_manifest,
        fallback_request=lambda resolved, payload: _json_response(
            {"backend": "cloud_run"}
        ),
        modal_status_checker=lambda: {},
        fallback_warmup=lambda resolved: None,
        circuit_registry=CircuitRegistry(time_source=lambda: clock[0]),
        modal_request_timeout_seconds=0.05,
        modal_probe_timeout_seconds=0.05,
        readiness_saturation_seconds=30.0,
        liveness_saturation_seconds=120.0,
        peer_health_store=store_a,
    )
    app_b = create_gateway_app(
        manifest_loader=_manifest,
        modal_request=lambda app_name, payload: _json_response(
            {"backend": "modal"}
        ),
        modal_health_probe=lambda app_name: None,
        modal_canary_probe=lambda: None,
        fallback_request=lambda resolved, payload: _json_response(
            {"backend": "cloud_run"}
        ),
        modal_status_checker=lambda: {},
        fallback_warmup=lambda resolved: None,
        circuit_registry=CircuitRegistry(time_source=lambda: clock[0]),
        readiness_saturation_seconds=30.0,
        liveness_saturation_seconds=120.0,
        peer_health_store=store_b,
    )
    client_b = app_b.test_client()

    try:
        # Trigger an abandoned task inside Worker A (without probing Worker A).
        with pytest.raises(TimeoutError, match="did not unwind"):
            worker_dispatch.call_modal_worker_dispatch(
                "modal-current",
                {
                    "method": "GET",
                    "path": "/liveness_check",
                    "query_string": "",
                    "headers": {},
                    "body": b"",
                },
                timeout_seconds=0.02,
            )
        assert app_a is not None
        # Switch sibling B to observe Worker A's published peer file only
        # (local abandoned_elapsed for B is mocked to None).
        monkeypatch.setattr(
            "policyengine_household_failover.cloud_run_gateway."
            "modal_async_abandoned_elapsed",
            lambda: None,
        )
        monkeypatch.setattr(
            "policyengine_household_failover.cloud_run_gateway."
            "modal_async_abandoned_duration",
            lambda: 0.0,
        )
        clock[0] = 1035.0
        assert client_b.get("/readiness_check").status_code == 503
        assert client_b.get("/liveness_check").status_code == 200
        clock[0] = 1125.0
        assert client_b.get("/liveness_check").status_code == 503

        # Once the abandoned task finishes, Worker A's listener clears the
        # peer file immediately so sibling B returns 200 without needing a
        # probe to hit Worker A.
        monkeypatch.setattr(
            "policyengine_household_failover.cloud_run_gateway."
            "modal_async_abandoned_elapsed",
            runner.abandoned_elapsed,
        )
        release.set()
        deadline = time.monotonic() + 2.0
        while (
            runner.abandoned_call_count() > 0 and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        assert client_b.get("/readiness_check").status_code == 200
        assert client_b.get("/liveness_check").status_code == 200
    finally:
        release.set()
        deadline = time.monotonic() + 2.0
        while (
            runner.abandoned_call_count() > 0 and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        runner.close()
