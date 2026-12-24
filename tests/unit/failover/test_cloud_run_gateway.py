import concurrent.futures
import http.client
import json
import sys
import threading
import types

from flask import Response
import pytest
from policyengine_observability import ObservabilityConfig
from policyengine_observability import ObservabilityRuntime
from policyengine_observability import RequestObservabilityContext

from policyengine_household_failover import cloud_run_gateway as gateway
from policyengine_household_failover.cloud_run_gateway import (
    CircuitRegistry,
    FallbackBackendUnavailable,
    GcsFailoverManifestLoader,
    ModalCircuitPolicy,
    ModalBackendUnavailable,
    ModalExecutorSaturated,
    _modal_canary_confirms_outage,
    _run_modal_operation,
    call_cloud_run_worker,
    create_gateway_app,
    modal_status_summary,
    probe_modal_canary,
    probe_modal_worker,
    warm_cloud_run_worker,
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
    captured_payloads = _install_fake_modal(
        monkeypatch,
        class_result={"status_code": 200, "body": b"OK", "headers": []},
    )

    probe_modal_worker("modal-current")

    assert captured_payloads == [
        {
            "method": "GET",
            "path": "/liveness_check",
            "query_string": "",
            "headers": {},
            "body": b"",
        }
    ]


def test_probe_modal_worker_liveness_supports_legacy_function(monkeypatch):
    captured_payloads = _install_fake_modal(
        monkeypatch,
        function_result={"status_code": 200, "body": b"OK", "headers": []},
    )

    probe_modal_worker("modal-current")

    assert captured_payloads[0]["path"] == "/liveness_check"


def test_probe_modal_canary_uses_configured_modal_app(monkeypatch):
    captured = {}

    class FakeModalFunction:
        @staticmethod
        def from_name(app_name, object_name, **kwargs):
            captured["app_name"] = app_name
            captured["object_name"] = object_name
            captured["kwargs"] = kwargs
            return types.SimpleNamespace(remote=lambda: {"ok": True})

    monkeypatch.setenv("MODAL_ENVIRONMENT", "testing")
    monkeypatch.setenv("HOUSEHOLD_MODAL_CANARY_APP_NAME", "custom-canary")
    monkeypatch.setenv(
        "HOUSEHOLD_FAILOVER_MODAL_CANARY_FUNCTION_NAME",
        "custom_ping",
    )
    monkeypatch.setitem(
        sys.modules,
        "modal",
        types.SimpleNamespace(Function=FakeModalFunction),
    )

    probe_modal_canary()

    assert captured == {
        "app_name": "custom-canary",
        "object_name": "custom_ping",
        "kwargs": {"environment_name": "testing"},
    }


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


def _install_fake_modal(
    monkeypatch,
    *,
    class_result=None,
    function_result=None,
):
    captured_payloads = []

    class NotFoundError(Exception):
        pass

    class FakeModalCls:
        @staticmethod
        def from_name(app_name, object_name, **kwargs):
            if class_result is None:
                raise NotFoundError()

            class FakeWorkerClass:
                def __call__(self):
                    return types.SimpleNamespace(
                        handle_household_request=types.SimpleNamespace(
                            remote=lambda payload: (
                                captured_payloads.append(payload)
                                or class_result
                            )
                        )
                    )

            return FakeWorkerClass()

    class FakeModalFunction:
        @staticmethod
        def from_name(app_name, object_name, **kwargs):
            return types.SimpleNamespace(
                remote=lambda payload: (
                    captured_payloads.append(payload) or function_result
                )
            )

    fake_modal = types.SimpleNamespace(
        Cls=FakeModalCls,
        Function=FakeModalFunction,
        exception=types.SimpleNamespace(NotFoundError=NotFoundError),
    )
    monkeypatch.setitem(sys.modules, "modal", fake_modal)
    return captured_payloads


@pytest.fixture
def restart_case(monkeypatch, request):
    clock = [0.0]
    monkeypatch.setattr(
        gateway, "time", types.SimpleNamespace(monotonic=lambda: clock[0])
    )
    monkeypatch.setattr(gateway, "_restarting", False)
    monkeypatch.setattr(gateway, "_timed_out", {})
    events = []
    restarts = []
    futures = []
    during_call = []
    during_backup = []
    probes = []
    circuits = CircuitRegistry()

    def record(event, **fields):
        if event == "gateway_process_restarting":
            events.append(fields)

    def fail(*args):
        for action in during_call:
            action()
        raise ModalBackendUnavailable()

    def backup(*args):
        for action in during_backup:
            action()
        return Response(status=200)

    def hang(count, *, probe=False, race=False):
        def submit(*args):
            future = concurrent.futures.Future()
            future.set_running_or_notify_cancel()
            futures.append(future)
            if race:
                # Complete between the running check and callback registration.
                def running():
                    future.set_result(None)
                    return True

                future.running = running
            return future

        executor = (
            gateway._MODAL_PROBE_EXECUTOR if probe else gateway._MODAL_EXECUTOR
        )
        run = gateway._run_modal_probe if probe else _run_modal_operation
        with monkeypatch.context() as patch:
            patch.setattr(executor, "submit", submit)
            for _ in range(count):
                with pytest.raises(ModalBackendUnavailable, match="timed out"):
                    run(lambda: None, timeout_seconds=0)

    monkeypatch.setattr(gateway, "record_event", record)
    app = create_gateway_app(
        manifest_loader=_manifest,
        modal_request=fail,
        fallback_request=backup,
        modal_health_probe=lambda name: probes.append(name),
        modal_canary_probe=lambda: probes.append("canary"),
        modal_status_checker=lambda: {},
        circuit_registry=circuits,
        circuit_policy=ModalCircuitPolicy(
            min_open_seconds=getattr(request, "param", 3600)
        ),
        restart_process=lambda: restarts.append(True),
    )
    try:
        yield types.SimpleNamespace(
            hang=hang,
            clock=clock,
            fail=lambda channel="current": app.test_client().post(
                "/us/calculate", json={"version": channel}
            ),
            circuits=circuits,
            probes=probes,
            futures=futures,
            during_call=during_call,
            during_backup=during_backup,
            events=events,
            restarts=restarts,
        )
    finally:
        for future in futures:
            if not future.done():
                future.set_result(None)


@pytest.mark.parametrize(
    "count,age,expected",
    [
        (8, 301, True),
        (8, 300, False),
        # A healthy call that takes the full 300 seconds Modal allows. The
        # gateway gave up on it after 90, so 210 are left.
        (8, 210, False),
        (7, 3600, False),
    ],
)
def test_restart_threshold(restart_case, count, age, expected):
    case = restart_case
    case.hang(count)
    case.clock[0] = age
    response = case.fail()
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "10"
    assert response.json["code"] == "backend_unavailable"
    assert len(case.restarts) == int(expected)
    assert case.events == ([{"stuck_calls": 8}] if expected else [])


@pytest.mark.parametrize("race", [False, True])
def test_restart_forgets_completed_call(restart_case, race):
    case = restart_case
    case.hang(7)
    case.hang(1, race=race)
    if not race:
        case.futures[-1].set_result(None)
    assert len(gateway._timed_out) == 7
    case.clock[0] = 301
    case.fail()
    assert not case.restarts
    case.hang(gateway.MODAL_EXECUTOR_MAX_WORKERS - 7)


def test_restart_ignores_probes(restart_case):
    case = restart_case
    case.hang(8, probe=True)
    case.clock[0] = 301
    case.fail()
    assert not case.restarts


@pytest.mark.parametrize("channel", ["current", "frontier"])
def test_restart_waits_for_failing_channel(restart_case, channel):
    case = restart_case
    case.hang(8)
    case.clock[0] = 301
    # Another request switches the channel to the backup during this call.
    case.during_call.append(lambda: case.circuits.open(channel))
    assert case.fail(channel).status_code == 503
    assert not case.restarts


@pytest.mark.parametrize(
    "failing,switched", [("current", "frontier"), ("frontier", "current")]
)
@pytest.mark.parametrize(
    "opened,probed,expected",
    [
        # Switched a moment ago, with no request on it since.
        (999, None, False),
        # Switched long ago and still getting requests. A new process would
        # send them to Modal again.
        (0, 701, False),
        # Switched long ago and idle.
        (0, 700, True),
        (0, None, True),
    ],
)
def test_restart_waits_for_other_channel_only_while_in_use(
    restart_case, failing, switched, opened, probed, expected
):
    case = restart_case
    case.hang(8)
    case.clock[0] = opened
    case.circuits.open(switched)
    if probed is not None:
        case.clock[0] = probed
        case.circuits.record_probe_attempt(switched)
    case.clock[0] = 1000
    assert case.fail(failing).status_code == 503
    assert len(case.restarts) == int(expected)


@pytest.mark.parametrize(
    "restart_case,asked,answered,checked,expected",
    [
        # Inside the default minimum open time, when no probe runs.
        (60, 59, 59, 301, False),
        # A configured minimum above the idle limit: still no probe.
        (3600, 701, 701, 1000, False),
        (3600, 700, 700, 1000, True),
        # A slow answer counts from its end.
        (3600, 690, 758, 1000, False),
    ],
    indirect=["restart_case"],
)
def test_restart_waits_for_a_backup_that_answered_recently(
    restart_case, asked, answered, checked, expected
):
    case = restart_case
    case.hang(8)
    case.circuits.open("frontier")
    case.clock[0] = asked
    case.during_backup.append(lambda: case.clock.__setitem__(0, answered))
    assert case.fail("frontier").status_code == 200
    assert case.circuits.state("frontier").last_probe_at == 0
    case.clock[0] = checked
    assert case.fail("current").status_code == 503
    assert len(case.restarts) == int(expected)


@pytest.mark.parametrize("ending", [1, 8])
def test_restart_recounts_calls_that_end_during_the_count(
    restart_case, ending
):
    """The first call ends while the last is checked, or all end right
    after the first count."""
    case = restart_case
    case.hang(8)
    case.clock[0] = 301
    last = case.futures[-1]
    still_running = last.running
    threads = []

    def running():
        result = still_running()
        if not threads:
            for future in case.futures[:ending]:
                # Its callback waits for the lock that the count holds.
                thread = threading.Thread(
                    target=future.set_result, args=(None,)
                )
                threads.append(thread)
                thread.start()
                while not future.done():
                    pass
        return result

    last.running = running
    assert case.fail().status_code == 503
    for thread in threads:
        thread.join(timeout=5)
    assert len(threads) == ending
    assert not case.restarts
    assert case.events == []
    assert len(gateway._timed_out) == 8 - ending


def test_restart_does_not_count_a_late_call_that_finishes(restart_case):
    """Modal's 300 seconds leave out the wait for a container, so a healthy
    call can last longer than 390 seconds. It counts only until it ends."""
    case = restart_case
    case.hang(8)
    # Given up on after 90 seconds, then 301 more.
    case.clock[0] = 301
    with gateway._restart_lock:
        assert gateway._stuck_calls() == 8
    case.futures[0].set_result(None)
    assert case.fail().status_code == 503
    assert not case.restarts


@pytest.mark.parametrize("force", ["", "modal"])
@pytest.mark.parametrize("on_backup", [False, True])
def test_restarting_process_sends_nothing_new_to_modal(
    restart_case, monkeypatch, force, on_backup
):
    case = restart_case
    monkeypatch.setenv("HOUSEHOLD_FAILOVER_FORCE_BACKEND", force)
    monkeypatch.setattr(gateway, "_restarting", True)
    case.during_call.append(lambda: pytest.fail("Modal was called"))
    if on_backup:
        case.circuits.open("current")
    # Past the minimum open time, when a probe would be due.
    case.clock[0] = 3601
    response = case.fail()
    if on_backup and not force:
        assert response.status_code == 200
        assert response.headers["X-PolicyEngine-Backend"] == "cloud_run"
    else:
        assert response.status_code == 503
        assert response.headers["Retry-After"] == "10"
        assert response.json["code"] == "backend_unavailable"
    assert case.probes == []


def test_restart_sends_an_alert(restart_case, monkeypatch):
    case = restart_case
    alerts = []
    monkeypatch.setattr(
        gateway,
        "notify_failover_lifecycle_event",
        lambda event, **fields: alerts.append(
            (event, fields, case.restarts[:])
        ),
    )
    case.hang(8)
    case.clock[0] = 301
    case.fail()
    # Handed over before the process starts to stop.
    assert alerts == [("gateway_process_restarting", {"stuck_calls": 8}, [])]
    assert case.restarts == [True]


def test_restart_goes_on_when_its_event_fails(restart_case, monkeypatch):
    case = restart_case

    def fail_to_record(event, **fields):
        if event == "gateway_process_restarting":
            raise RuntimeError("made-up logging error")

    monkeypatch.setattr(gateway, "record_event", fail_to_record)
    case.hang(8)
    case.clock[0] = 301
    assert case.fail().status_code == 503
    assert case.restarts == [True]


def test_restart_waits_for_a_backup_that_is_still_answering(restart_case):
    case = restart_case
    case.hang(8)
    case.circuits.open("frontier")
    case.clock[0] = 1000
    replies = []
    case.during_backup.append(lambda: replies.append(case.fail("current")))
    assert case.fail("frontier").status_code == 200
    assert [reply.status_code for reply in replies] == [503]
    assert not case.restarts


def test_restart_once_on_concurrent_saturation(restart_case):
    case = restart_case
    case.hang(gateway.MODAL_EXECUTOR_MAX_WORKERS)
    case.clock[0] = 301
    barrier = threading.Barrier(12)

    def request():
        barrier.wait(timeout=5)
        return case.fail().status_code

    with concurrent.futures.ThreadPoolExecutor(12) as pool:
        responses = [pool.submit(request) for _ in range(12)]
        assert all(r.result() == 503 for r in responses)
    assert case.restarts == [True]
    assert case.events == [{"stuck_calls": 32}]


def test_restart_ignores_calls_still_waiting(restart_case):
    case = restart_case
    size = gateway.MODAL_EXECUTOR_MAX_WORKERS
    started = threading.Barrier(size + 1)
    release = threading.Event()

    def slow():
        started.wait(timeout=5)
        release.wait()

    with concurrent.futures.ThreadPoolExecutor(size) as pool:
        calls = [
            pool.submit(_run_modal_operation, slow, timeout_seconds=90)
            for _ in range(size)
        ]
        try:
            started.wait(timeout=5)
            case.clock[0] = 3600
            assert case.fail().status_code == 503
            assert not case.restarts
        finally:
            release.set()
        for call in calls:
            call.result()


@pytest.mark.parametrize("path", ["/us/calculate", "/uk/calculate_demo"])
@pytest.mark.parametrize("version", ["current", "frontier"])
def test__household_text_in_no_supported_format__reaches_no_worker(
    path, version
):
    calls = []

    def record(*args):
        calls.append(args)
        return _json_response({})

    client = _client(modal_request=record, fallback_request=record)
    household = {"people": {"you": {"age": {"2026": "12 apples!"}}}}

    response = client.post(
        path, json={"version": version, "household": household}
    )

    assert response.status_code == 400
    assert response.get_json()["message"] == (
        "Value at `household/people/you/age/2026` is not in a supported "
        "format."
    )
    assert calls == []
