from dataclasses import dataclass
import json
from types import SimpleNamespace

from flask import Flask, request
import pytest

from policyengine_household_common import gateway
from policyengine_household_common.cloud_run_responses import (
    CLOUD_RUN_BUFFERED_RESPONSE_LIMIT_BYTES,
    STREAMED_RESPONSE_THRESHOLD_BYTES,
)
from policyengine_household_common.gateway import (
    RequestVersionError,
    build_worker_request,
    country_and_endpoint,
    extract_requested_version,
    response_from_worker_result,
)
from policyengine_observability import (
    OBSERVABILITY_INTERNAL_DISPATCH_HEADER,
    REQUEST_ID_HEADER,
    TRACEPARENT_HEADER,
)


@dataclass(frozen=True)
class StubRoute:
    requested_version: str
    channel: str


def test_extract_requested_version_removes_version_from_object_body():
    body, version = extract_requested_version(
        b'{"version":"frontier","household":{}}'
    )

    assert version == "frontier"
    assert json.loads(body) == {"household": {}}


@pytest.mark.parametrize(
    "body",
    [b'["frontier"]', b'"frontier"', b"123", b"null"],
)
def test_extract_requested_version_preserves_non_object_json(body):
    rewritten, version = extract_requested_version(body)

    assert version == "current"
    assert rewritten == body


def test_extract_requested_version_rejects_non_string_version():
    with pytest.raises(RequestVersionError, match="must be a string"):
        extract_requested_version(b'{"version":{"channel":"frontier"}}')


def test_country_and_endpoint_identifies_supported_country_route():
    assert country_and_endpoint("/us/calculate") == ("us", "calculate")
    assert country_and_endpoint("/specification") == (None, None)
    assert country_and_endpoint("/zz/calculate") == (None, None)


def test_build_worker_request_uses_explicit_http_request(monkeypatch):
    app = Flask(__name__)
    monkeypatch.setattr(
        gateway,
        "current_context",
        lambda: SimpleNamespace(request_id="request-123"),
    )
    monkeypatch.setattr(
        gateway,
        "traceparent_header",
        lambda: "00-trace-parent",
    )

    with app.test_request_context(
        "/us/calculate?mode=test",
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Host": "public.example",
            "X-Test-Header": "forwarded",
        },
        data=b'{"household":{}}',
    ):
        payload = build_worker_request(
            request,
            path="us/calculate",
            body=request.get_data(),
            route=StubRoute(
                requested_version="frontier",
                channel="frontier",
            ),
        )

    assert payload == {
        "method": "POST",
        "path": "us/calculate",
        "query_string": "mode=test",
        "headers": {
            "Content-Type": "application/json",
            "X-Test-Header": "forwarded",
            REQUEST_ID_HEADER: "request-123",
            OBSERVABILITY_INTERNAL_DISPATCH_HEADER: "1",
            TRACEPARENT_HEADER: "00-trace-parent",
        },
        "body": b'{"household":{}}',
        "modal_routing": {
            "requested_version": "frontier",
            "resolved_channel": "frontier",
        },
    }


def test_response_from_worker_result_builds_flask_response():
    response = response_from_worker_result(
        {
            "status_code": 202,
            "body": "accepted",
            "headers": [("X-Worker", "modal")],
        }
    )

    assert response.status_code == 202
    assert response.get_data() == b"accepted"
    assert response.headers["X-Worker"] == "modal"


@pytest.mark.parametrize(
    ("body_size_bytes", "expect_streamed"),
    [
        (STREAMED_RESPONSE_THRESHOLD_BYTES, False),
        (STREAMED_RESPONSE_THRESHOLD_BYTES + 1, True),
        (CLOUD_RUN_BUFFERED_RESPONSE_LIMIT_BYTES + 1, True),
    ],
)
def test_response_from_worker_result_streams_only_bodies_over_threshold(
    body_size_bytes, expect_streamed
):
    worker_body = b"x" * body_size_bytes
    gateway_app = Flask(__name__)

    @gateway_app.get("/analytics/calculate/requests")
    def analytics_requests():
        return response_from_worker_result(
            {
                "status_code": 200,
                "body": worker_body,
                "headers": [("Content-Type", "application/json")],
            }
        )

    response = gateway_app.test_client().get("/analytics/calculate/requests")

    assert response.status_code == 200
    assert response.headers["Content-Type"] == "application/json"
    if expect_streamed:
        assert "Content-Length" not in response.headers
    else:
        assert response.headers["Content-Length"] == str(body_size_bytes)
    assert response.get_data() == worker_body


def _gateway_app_returning(worker_result):
    gateway_app = Flask(__name__)

    @gateway_app.get("/analytics/calculate/requests")
    def analytics_requests():
        return response_from_worker_result(worker_result)

    return gateway_app


def test_response_from_worker_result_treats_none_body_as_empty():
    gateway_app = _gateway_app_returning(
        {
            "status_code": 200,
            "body": None,
            "headers": [("X-Worker", "modal")],
        }
    )

    response = gateway_app.test_client().get("/analytics/calculate/requests")

    assert response.status_code == 200
    assert response.get_data() == b""
    assert response.headers["X-Worker"] == "modal"


@pytest.mark.parametrize(
    "body_size_bytes",
    [1024, STREAMED_RESPONSE_THRESHOLD_BYTES + 1],
)
def test_response_from_worker_result_ignores_worker_framing_headers(
    body_size_bytes,
):
    worker_body = b"x" * body_size_bytes
    gateway_app = _gateway_app_returning(
        {
            "status_code": 200,
            "body": worker_body,
            "headers": [
                ("Content-Type", "application/json"),
                ("Content-Length", "1"),
                ("Transfer-Encoding", "chunked"),
            ],
        }
    )

    response = gateway_app.test_client().get("/analytics/calculate/requests")

    assert response.status_code == 200
    assert "Transfer-Encoding" not in response.headers
    if body_size_bytes > STREAMED_RESPONSE_THRESHOLD_BYTES:
        assert "Content-Length" not in response.headers
    else:
        assert response.headers["Content-Length"] == str(body_size_bytes)
    assert response.get_data() == worker_body
