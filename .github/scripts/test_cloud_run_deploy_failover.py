import os
from pathlib import Path
import subprocess
import sys

import yaml


def test_cloud_run_gateway_image_stays_slim_and_lockfile_pinned():
    dockerfile = Path("gcp/cloud_run/gateway.Dockerfile").read_text()
    pyproject = Path(
        "projects/cloud-run-failover-api/pyproject.toml"
    ).read_text()

    # The gateway installs its member's locked closure (which carries
    # policyengine-observability[flask,google]) rather than a
    # hand-maintained pip list.
    assert "uv sync --frozen --no-install-workspace" in dockerfile
    assert "--package policyengine-household-failover-api" in dockerfile
    assert "--extra worker" not in dockerfile
    assert "pip_install" not in dockerfile
    assert "numpy" not in dockerfile
    assert '"policyengine-household-common[auth]==' in pyproject


def test_cloud_run_deploy_failover_deploys_workers_manifest_and_gateway(
    tmp_path,
):
    log_path = tmp_path / "commands.log"
    output_path = tmp_path / "github-output.txt"
    _write_fake_uv(tmp_path, log_path)
    _write_fake_docker(tmp_path, log_path)
    _write_fake_gcloud(tmp_path, log_path)
    _write_fake_curl(tmp_path, log_path)

    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "UV_BIN": str(tmp_path / "uv"),
        "DOCKER_BIN": str(tmp_path / "docker"),
        "GCLOUD_BIN": str(tmp_path / "gcloud"),
        "CURL_BIN": str(tmp_path / "curl"),
        "GITHUB_OUTPUT": str(output_path),
        "GITHUB_SHA": "abc123",
        "MODAL_ENVIRONMENT": "staging",
        "GOOGLE_CLOUD_PROJECT": "policyengine-test",
        "HOUSEHOLD_FAILOVER_MANIFEST_BUCKET": "manifest-bucket",
        "MODAL_TOKEN_ID": "modal-token-id@example",
        "MODAL_TOKEN_SECRET": "modal-token,secret@example",
        "HOUSEHOLD_CLOUD_RUN_GATEWAY_SERVICE_ACCOUNT": (
            "household-api-gateway@policyengine-test.iam.gserviceaccount.com"
        ),
        "HOUSEHOLD_CLOUD_RUN_WORKER_SERVICE_ACCOUNT": (
            "household-api-worker@policyengine-test.iam.gserviceaccount.com"
        ),
        "HOUSEHOLD_ANALYTICS_WRITER_URL": (
            "https://household-api-staging-analytics-writer.run.app"
        ),
        "ANALYTICS__CLOUD_TASKS__PROJECT": "policyengine-test",
        "ANALYTICS__CLOUD_TASKS__LOCATION": "us-central1",
        "ANALYTICS__CLOUD_TASKS__QUEUE": "analytics-writes",
        "ANALYTICS__CLOUD_TASKS__SERVICE_ACCOUNT_EMAIL": (
            "tasks@policyengine-test.iam.gserviceaccount.com"
        ),
        "AUTH__ENABLED": "true",
        "AUTH0_ADDRESS_NO_DOMAIN": "auth.example.com",
        "AUTH0_AUDIENCE_NO_DOMAIN": "api.example.com",
        "ANALYTICS__ENABLED": "true",
        "USER_ANALYTICS_DB_CONNECTION_NAME": "project:region:db",
        "USER_ANALYTICS_DB_USERNAME": "analytics-user",
        "USER_ANALYTICS_DB_PASSWORD": "analytics@password,with,comma",
        "HOUSEHOLD_FAILOVER_MODAL_REQUEST_TIMEOUT_SECONDS": "45",
        "HOUSEHOLD_FAILOVER_MODAL_PROBE_TIMEOUT_SECONDS": "5",
        "HOUSEHOLD_MODAL_CANARY_APP_NAME": "household-canary",
        "HOUSEHOLD_FAILOVER_MODAL_CANARY_FUNCTION_NAME": "ping",
        "HOUSEHOLD_FAILOVER_MODAL_CANARY_TIMEOUT_SECONDS": "4",
        "HOUSEHOLD_FAILOVER_MODAL_FAILURE_MIN_COUNT": "10",
        "HOUSEHOLD_FAILOVER_MODAL_UNCONFIRMED_FAILURE_MIN_COUNT": "15",
        "HOUSEHOLD_FAILOVER_MODAL_UNCONFIRMED_FAILURE_WINDOW_SECONDS": "300",
        "HOUSEHOLD_FAILOVER_MODAL_SUSTAINED_FAILURE_SECONDS": "180",
        "HOUSEHOLD_FAILOVER_MODAL_SUSTAINED_FAILURE_MIN_COUNT": "3",
        "HOUSEHOLD_FAILOVER_MODAL_FAILURE_RATE": "0.5",
        "HOUSEHOLD_FAILOVER_MODAL_FAILURE_WINDOW_SECONDS": "60",
        "HOUSEHOLD_FAILOVER_MODAL_MIN_OPEN_SECONDS": "60",
        "HOUSEHOLD_FAILOVER_MODAL_RECOVERY_SUCCESSES": "3",
        "HOUSEHOLD_FAILOVER_READINESS_SATURATION_SECONDS": "30",
        "HOUSEHOLD_FAILOVER_LIVENESS_SATURATION_SECONDS": "120",
        "HOUSEHOLD_FAILOVER_SLACK_WEBHOOK_URL": "https://example.com/webhook",
        "HOUSEHOLD_FAILOVER_SLACK_TIMEOUT_SECONDS": "2",
        "HOUSEHOLD_FAILOVER_SLACK_COOLDOWN_SECONDS": "300",
        "HOUSEHOLD_FAILOVER_RATE_LIMIT_ENABLED": "false",
        "HOUSEHOLD_FAILOVER_TRUSTED_PROXY_COUNT": "2",
        "OBSERVABILITY_ENABLED": "true",
        "OBSERVABILITY_GOOGLE_CLOUD_PROJECT": "policyengine-observability",
        "OBSERVABILITY_GOOGLE_CLOUD_LOG_NAME": "household-logs",
        "OBSERVABILITY_LOG_RAW_IP": "false",
        "OBSERVABILITY_LOG_DESTINATIONS": "stdout",
        "OBSERVABILITY_LOG_PROFILE": "plain-sync",
        "OBSERVABILITY_LOG_QUEUE_MAXSIZE": "500",
        "OBSERVABILITY_LOG_QUEUE_CLOSE_TIMEOUT_SECONDS": "1.5",
        "OBSERVABILITY_GOOGLE_WRITE_TIMEOUT_SECONDS": "5",
        "OBSERVABILITY_METRIC_ATTRIBUTE_KEYS": "ignored",
        "OBSERVABILITY_REQUEST_LOGS_ENABLED": "true",
        "OTEL_ENABLED": "true",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "https://otel.example.com",
        "OTEL_EXPORTER_OTLP_HEADERS": "api-key=ignored",
        "OTEL_EXPORTER_OTLP_INSECURE": "false",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
        "OTEL_SERVICE_NAME": "ignored",
    }

    result = subprocess.run(
        ["bash", ".github/scripts/cloud-run-deploy-failover.sh"],
        capture_output=True,
        env=env,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    log = log_path.read_text()
    assert "analytics_writer.Dockerfile" not in log
    assert (
        "gcloud run deploy household-api-staging-analytics-writer" not in log
    )
    assert "docker build --file gcp/cloud_run/worker.Dockerfile" in log
    assert (
        'HOUSEHOLD_FAILOVER_PACKAGE_VERSIONS_JSON={"uk":"2.88.18","us":"2.0.0"}'
        in log
    )
    assert "gcloud run deploy household-api-staging-current-worker" in log
    assert "gcloud run deploy household-api-staging-frontier-worker" in log
    assert "--no-allow-unauthenticated --min-instances 0" in log
    assert "--concurrency 5" in log
    assert log.count("--timeout 1200") == 3
    assert "WEB_TIMEOUT: |-" in log
    assert "ANALYTICS__ASYNC__ENABLED" not in log
    assert "ANALYTICS__CLOUD_TASKS__QUEUE: |-" in log
    assert "  analytics-writes" in log
    assert "ANALYTICS__CLOUD_TASKS__TARGET_URL: |-" in log
    assert (
        "  https://household-api-staging-analytics-writer.run.app/"
        "internal/analytics/calculate/write" in log
    )
    assert "ANALYTICS__CLOUD_TASKS__OIDC_AUDIENCE: |-" in log
    assert "  https://household-api-staging-analytics-writer.run.app" in log
    assert "OBSERVABILITY_ENVIRONMENT: |-" in log
    assert "  staging" in log
    assert "OBSERVABILITY_PLATFORM: |-" in log
    assert "  google_cloud_run" in log
    assert (
        "OBSERVABILITY_GOOGLE_CLOUD_PROJECT: |-\n"
        "  policyengine-observability\n"
    ) in log
    assert "OBSERVABILITY_GOOGLE_CLOUD_LOG_NAME: |-" in log
    assert "OBSERVABILITY_ENABLED: |-" in log
    assert "OBSERVABILITY_LOG_DESTINATIONS: |-" in log
    assert "OBSERVABILITY_LOG_PROFILE: |-" in log
    assert "OBSERVABILITY_LOG_QUEUE_MAXSIZE: |-" in log
    assert "OBSERVABILITY_LOG_QUEUE_CLOSE_TIMEOUT_SECONDS: |-" in log
    assert "OBSERVABILITY_GOOGLE_WRITE_TIMEOUT_SECONDS: |-" in log
    assert "OBSERVABILITY_LOG_RAW_IP: |-" in log
    assert "OBSERVABILITY_REQUEST_LOGS_ENABLED: |-" in log
    assert "OBSERVABILITY_METRIC_ATTRIBUTE_KEYS" not in log
    assert "OTEL_ENABLED" not in log
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in log
    assert "OTEL_EXPORTER_OTLP_HEADERS" not in log
    assert "OTEL_EXPORTER_OTLP_INSECURE" not in log
    assert "OTEL_EXPORTER_OTLP_PROTOCOL" not in log
    assert "OTEL_SERVICE_NAME" not in log
    assert "cloud_run_apply_scaling_controls.py" in log
    assert "--scaling-concurrency-target 0.3" in log
    # Startup probes: 2 upfront --validate-only checks + 2 worker applies +
    # 1 gateway apply (which also attaches the gateway livenessProbe).
    assert log.count("cloud_run_apply_startup_probe.py") == 5
    assert log.count("--validate-only") == 2
    assert (
        log.count(
            "--path /liveness_check --period-seconds 5 "
            "--timeout-seconds 3 --failure-threshold 60"
        )
        == 3
    )
    assert (
        log.count(
            "--path /liveness_check --period-seconds 2 "
            "--timeout-seconds 2 --failure-threshold 30 "
            "--liveness-path /liveness_check --liveness-period-seconds 30 "
            "--liveness-timeout-seconds 5 --liveness-failure-threshold 3"
        )
        == 2
    )
    assert log.count("--liveness-path") == 2
    # 2 worker scaling replaces + 2 worker probe replaces + 1 gateway probe.
    assert log.count("gcloud run services replace") == 5
    assert "--env-vars-file=" in log
    assert "--set-env-vars" not in log
    assert (
        "--set-secrets=USER_ANALYTICS_DB_PASSWORD="
        "household-api-staging-USER_ANALYTICS_DB_PASSWORD:latest" in log
    )
    assert (
        "--set-secrets=MODAL_TOKEN_ID="
        "household-api-staging-MODAL_TOKEN_ID:latest,"
        "MODAL_TOKEN_SECRET=household-api-staging-MODAL_TOKEN_SECRET:latest,"
        "HOUSEHOLD_FAILOVER_SLACK_WEBHOOK_URL="
        "household-api-staging-HOUSEHOLD_FAILOVER_SLACK_WEBHOOK_URL:latest"
        in log
    )
    assert "gcloud secrets versions add" in log
    assert "add-iam-policy-binding" not in log
    assert "analytics@password,with,comma" not in log
    assert "modal-token,secret@example" not in log
    assert "https://example.com/webhook" not in log
    assert log.count("HOUSEHOLD_FAILOVER_SLACK_WEBHOOK_URL=") == 1
    assert "gcloud storage cp" in log
    assert "gs://manifest-bucket/staging/failover-manifest.json" in log
    assert "gcloud run deploy household-api-staging-gateway" in log
    assert "HOUSEHOLD_MODAL_CANARY_APP_NAME: |-" in log
    assert "  household-canary" in log
    assert "HOUSEHOLD_FAILOVER_MODAL_CANARY_FUNCTION_NAME: |-" in log
    assert "HOUSEHOLD_FAILOVER_MODAL_CANARY_TIMEOUT_SECONDS: |-" in log
    assert "HOUSEHOLD_FAILOVER_MODAL_FAILURE_MIN_COUNT: |-" in log
    assert "HOUSEHOLD_FAILOVER_MODAL_UNCONFIRMED_FAILURE_MIN_COUNT: |-" in log
    assert (
        "HOUSEHOLD_FAILOVER_MODAL_UNCONFIRMED_FAILURE_WINDOW_SECONDS: |-"
        in log
    )
    assert "HOUSEHOLD_FAILOVER_MODAL_SUSTAINED_FAILURE_SECONDS: |-" in log
    assert "HOUSEHOLD_FAILOVER_MODAL_SUSTAINED_FAILURE_MIN_COUNT: |-" in log
    assert "HOUSEHOLD_FAILOVER_MODAL_FAILURE_RATE: |-" in log
    assert "HOUSEHOLD_FAILOVER_MODAL_FAILURE_WINDOW_SECONDS: |-" in log
    assert "HOUSEHOLD_FAILOVER_MODAL_MIN_OPEN_SECONDS: |-" in log
    assert "HOUSEHOLD_FAILOVER_MODAL_RECOVERY_SUCCESSES: |-" in log
    assert "HOUSEHOLD_FAILOVER_READINESS_SATURATION_SECONDS: |-" in log
    assert "HOUSEHOLD_FAILOVER_LIVENESS_SATURATION_SECONDS: |-" in log
    assert "HOUSEHOLD_FAILOVER_CLOUD_RUN_WORKER_TIMEOUT_SECONDS: |-" in log
    assert "  900" in log
    assert "HOUSEHOLD_FAILOVER_SLACK_TIMEOUT_SECONDS: |-" in log
    assert "  2" in log
    assert "HOUSEHOLD_FAILOVER_SLACK_COOLDOWN_SECONDS: |-" in log
    assert "  300" in log
    expected_auth0_env = {
        "AUTH0_ADDRESS_NO_DOMAIN": "auth.example.com",
        "AUTH0_AUDIENCE_NO_DOMAIN": "api.example.com",
    }
    for service in (
        "household-api-staging-current-worker",
        "household-api-staging-frontier-worker",
        "household-api-staging-gateway",
    ):
        deployed_env = yaml.safe_load(
            (tmp_path / f"{service}-env.yaml").read_text()
        )
        for key, value in expected_auth0_env.items():
            assert deployed_env[key] == value
    gateway_env = yaml.safe_load(
        (tmp_path / "household-api-staging-gateway-env.yaml").read_text()
    )
    assert gateway_env["WEB_THREADS"] == "40"
    assert gateway_env["HOUSEHOLD_FAILOVER_RATE_LIMIT_ENABLED"] == "false"
    assert gateway_env["HOUSEHOLD_FAILOVER_TRUSTED_PROXY_COUNT"] == "2"
    worker_env = yaml.safe_load(
        (
            tmp_path / "household-api-staging-current-worker-env.yaml"
        ).read_text()
    )
    # Per-caller limits run only in the public gateway.
    assert "HOUSEHOLD_FAILOVER_RATE_LIMIT_ENABLED" not in worker_env
    assert "HOUSEHOLD_FAILOVER_TRUSTED_PROXY_COUNT" not in worker_env
    assert "--allow-unauthenticated --min-instances 1" in log
    assert "--concurrency 32" in log
    assert (
        "--service-account "
        "household-api-worker@policyengine-test.iam.gserviceaccount.com" in log
    )
    assert (
        "--service-account "
        "household-api-gateway@policyengine-test.iam.gserviceaccount.com"
        in log
    )
    assert "123456789-compute@developer.gserviceaccount.com" not in log
    assert "--ingress" not in log
    assert "gateway_url=https://household-api-staging-gateway.run.app" in (
        output_path.read_text()
    )
    assert "analytics_writer_url=" not in output_path.read_text()


def test_cloud_run_deploy_failover_requires_manifest_bucket(tmp_path):
    log_path = tmp_path / "commands.log"
    _write_fake_gcloud(tmp_path, log_path)

    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "MODAL_ENVIRONMENT": "staging",
        "GOOGLE_CLOUD_PROJECT": "policyengine-test",
    }
    env.pop("HOUSEHOLD_FAILOVER_MANIFEST_BUCKET", None)

    result = subprocess.run(
        ["bash", ".github/scripts/cloud-run-deploy-failover.sh"],
        capture_output=True,
        env=env,
        text=True,
    )

    assert result.returncode == 1
    assert "HOUSEHOLD_FAILOVER_MANIFEST_BUCKET" in result.stdout


def test_cloud_run_deploy_failover_requires_service_accounts(tmp_path):
    log_path = tmp_path / "commands.log"
    _write_fake_gcloud(tmp_path, log_path)

    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "MODAL_ENVIRONMENT": "staging",
        "GOOGLE_CLOUD_PROJECT": "policyengine-test",
        "HOUSEHOLD_FAILOVER_MANIFEST_BUCKET": "manifest-bucket",
        "MODAL_TOKEN_ID": "modal-token-id",
        "MODAL_TOKEN_SECRET": "modal-token-secret",
    }
    env.pop("HOUSEHOLD_CLOUD_RUN_GATEWAY_SERVICE_ACCOUNT", None)
    env.pop("HOUSEHOLD_CLOUD_RUN_WORKER_SERVICE_ACCOUNT", None)

    result = subprocess.run(
        ["bash", ".github/scripts/cloud-run-deploy-failover.sh"],
        capture_output=True,
        env=env,
        text=True,
    )

    assert result.returncode == 1
    assert "HOUSEHOLD_CLOUD_RUN_GATEWAY_SERVICE_ACCOUNT" in result.stdout
    assert "HOUSEHOLD_CLOUD_RUN_WORKER_SERVICE_ACCOUNT" in result.stdout


def test_cloud_run_deploy_failover_requires_analytics_writer_url_when_analytics_enabled(
    tmp_path,
):
    log_path = tmp_path / "commands.log"
    _write_fake_gcloud(tmp_path, log_path)

    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "MODAL_ENVIRONMENT": "staging",
        "GOOGLE_CLOUD_PROJECT": "policyengine-test",
        "HOUSEHOLD_FAILOVER_MANIFEST_BUCKET": "manifest-bucket",
        "MODAL_TOKEN_ID": "modal-token-id",
        "MODAL_TOKEN_SECRET": "modal-token-secret",
        "HOUSEHOLD_CLOUD_RUN_GATEWAY_SERVICE_ACCOUNT": (
            "household-api-gateway@policyengine-test.iam.gserviceaccount.com"
        ),
        "HOUSEHOLD_CLOUD_RUN_WORKER_SERVICE_ACCOUNT": (
            "household-api-worker@policyengine-test.iam.gserviceaccount.com"
        ),
        "AUTH0_ADDRESS_NO_DOMAIN": "auth.example.com",
        "AUTH0_AUDIENCE_NO_DOMAIN": "api.example.com",
        "ANALYTICS__ENABLED": "true",
    }
    env.pop("HOUSEHOLD_ANALYTICS_WRITER_URL", None)

    result = subprocess.run(
        ["bash", ".github/scripts/cloud-run-deploy-failover.sh"],
        capture_output=True,
        env=env,
        text=True,
    )

    assert result.returncode == 1
    assert "HOUSEHOLD_ANALYTICS_WRITER_URL" in result.stdout


def test_cloud_run_deploy_failover_requires_modal_credentials(tmp_path):
    log_path = tmp_path / "commands.log"
    _write_fake_gcloud(tmp_path, log_path)

    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "MODAL_ENVIRONMENT": "staging",
        "GOOGLE_CLOUD_PROJECT": "policyengine-test",
        "HOUSEHOLD_FAILOVER_MANIFEST_BUCKET": "manifest-bucket",
    }
    env.pop("MODAL_TOKEN_ID", None)
    env.pop("MODAL_TOKEN_SECRET", None)

    result = subprocess.run(
        ["bash", ".github/scripts/cloud-run-deploy-failover.sh"],
        capture_output=True,
        env=env,
        text=True,
    )

    assert result.returncode == 1
    assert "MODAL_TOKEN_ID" in result.stdout
    assert "MODAL_TOKEN_SECRET" in result.stdout
    assert not log_path.exists()


def test_cloud_run_deploy_failover_requires_analytics_cloud_tasks_config(
    tmp_path,
):
    env = {
        **os.environ,
        "MODAL_ENVIRONMENT": "staging",
        "GOOGLE_CLOUD_PROJECT": "policyengine-test",
        "HOUSEHOLD_FAILOVER_MANIFEST_BUCKET": "manifest-bucket",
        "MODAL_TOKEN_ID": "modal-token-id@example",
        "MODAL_TOKEN_SECRET": "modal-token,secret@example",
        "HOUSEHOLD_CLOUD_RUN_GATEWAY_SERVICE_ACCOUNT": (
            "household-api-gateway@policyengine-test.iam.gserviceaccount.com"
        ),
        "HOUSEHOLD_CLOUD_RUN_WORKER_SERVICE_ACCOUNT": (
            "household-api-worker@policyengine-test.iam.gserviceaccount.com"
        ),
        "AUTH0_ADDRESS_NO_DOMAIN": "auth.example.com",
        "AUTH0_AUDIENCE_NO_DOMAIN": "api.example.com",
        "HOUSEHOLD_ANALYTICS_WRITER_URL": (
            "https://household-api-staging-analytics-writer.run.app"
        ),
        "ANALYTICS__ENABLED": "true",
    }
    for key in (
        "ANALYTICS__CLOUD_TASKS__PROJECT",
        "ANALYTICS__CLOUD_TASKS__LOCATION",
        "ANALYTICS__CLOUD_TASKS__QUEUE",
        "ANALYTICS__CLOUD_TASKS__SERVICE_ACCOUNT_EMAIL",
    ):
        env.pop(key, None)

    result = subprocess.run(
        ["bash", ".github/scripts/cloud-run-deploy-failover.sh"],
        capture_output=True,
        env=env,
        text=True,
    )

    assert result.returncode == 1
    assert "ANALYTICS__CLOUD_TASKS__PROJECT" in result.stdout
    assert "ANALYTICS__CLOUD_TASKS__LOCATION" in result.stdout
    assert "ANALYTICS__CLOUD_TASKS__QUEUE" in result.stdout
    assert "ANALYTICS__CLOUD_TASKS__SERVICE_ACCOUNT_EMAIL" in result.stdout


def test_cloud_run_deploy_failover_accepts_bootstrapped_writer_urls(
    tmp_path,
):
    log_path = tmp_path / "commands.log"
    output_path = tmp_path / "github-output.txt"
    _write_fake_uv(tmp_path, log_path)
    _write_fake_docker(tmp_path, log_path)
    _write_fake_gcloud(tmp_path, log_path)
    _write_fake_curl(tmp_path, log_path)

    bootstrapped_writer_url = (
        "https://household-api-staging-analytics-writer-"
        "c2mzljnz4q-uc.a.run.app"
    )
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "UV_BIN": str(tmp_path / "uv"),
        "DOCKER_BIN": str(tmp_path / "docker"),
        "GCLOUD_BIN": str(tmp_path / "gcloud"),
        "CURL_BIN": str(tmp_path / "curl"),
        "GITHUB_OUTPUT": str(output_path),
        "GITHUB_SHA": "abc123",
        "MODAL_ENVIRONMENT": "staging",
        "GOOGLE_CLOUD_PROJECT": "policyengine-test",
        "HOUSEHOLD_FAILOVER_MANIFEST_BUCKET": "manifest-bucket",
        "MODAL_TOKEN_ID": "modal-token-id@example",
        "MODAL_TOKEN_SECRET": "modal-token,secret@example",
        "HOUSEHOLD_CLOUD_RUN_GATEWAY_SERVICE_ACCOUNT": (
            "household-api-gateway@policyengine-test.iam.gserviceaccount.com"
        ),
        "HOUSEHOLD_CLOUD_RUN_WORKER_SERVICE_ACCOUNT": (
            "household-api-worker@policyengine-test.iam.gserviceaccount.com"
        ),
        "AUTH0_ADDRESS_NO_DOMAIN": "auth.example.com",
        "AUTH0_AUDIENCE_NO_DOMAIN": "api.example.com",
        "HOUSEHOLD_ANALYTICS_WRITER_URL": bootstrapped_writer_url,
        "ANALYTICS__ENABLED": "true",
        "ANALYTICS__CLOUD_TASKS__PROJECT": "policyengine-test",
        "ANALYTICS__CLOUD_TASKS__LOCATION": "us-central1",
        "ANALYTICS__CLOUD_TASKS__QUEUE": "analytics-writes",
        "ANALYTICS__CLOUD_TASKS__TARGET_URL": (
            f"{bootstrapped_writer_url}/internal/analytics/calculate/write"
        ),
        "ANALYTICS__CLOUD_TASKS__SERVICE_ACCOUNT_EMAIL": (
            "household-analytics-tasks@policyengine-test.iam.gserviceaccount.com"
        ),
        "ANALYTICS__CLOUD_TASKS__OIDC_AUDIENCE": bootstrapped_writer_url,
    }

    result = subprocess.run(
        ["bash", ".github/scripts/cloud-run-deploy-failover.sh"],
        capture_output=True,
        env=env,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    log = log_path.read_text()
    assert (
        f"{bootstrapped_writer_url}/internal/analytics/calculate/write" in log
    )
    assert f"  {bootstrapped_writer_url}" in log


def test_cloud_run_deploy_failover_omits_unset_optional_config(
    tmp_path,
):
    log_path = tmp_path / "commands.log"
    output_path = tmp_path / "github-output.txt"
    _write_fake_uv(tmp_path, log_path)
    _write_fake_docker(tmp_path, log_path)
    _write_fake_gcloud(tmp_path, log_path)
    _write_fake_curl(tmp_path, log_path)

    env = {
        # Strip inherited observability vars: this scenario also pins
        # that unset knobs stay out of the deploy env (package defaults
        # govern unless deliberately overridden).
        **{
            key: value
            for key, value in os.environ.items()
            if not key.startswith("OBSERVABILITY_")
            and key
            not in {
                "AUTH0_ADDRESS_NO_DOMAIN",
                "AUTH0_AUDIENCE_NO_DOMAIN",
            }
        },
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "UV_BIN": str(tmp_path / "uv"),
        "DOCKER_BIN": str(tmp_path / "docker"),
        "GCLOUD_BIN": str(tmp_path / "gcloud"),
        "CURL_BIN": str(tmp_path / "curl"),
        "GITHUB_OUTPUT": str(output_path),
        "GITHUB_SHA": "abc123",
        "MODAL_ENVIRONMENT": "staging",
        "GOOGLE_CLOUD_PROJECT": "policyengine-test",
        "HOUSEHOLD_FAILOVER_MANIFEST_BUCKET": "manifest-bucket",
        "MODAL_TOKEN_ID": "modal-token-id@example",
        "MODAL_TOKEN_SECRET": "modal-token,secret@example",
        "HOUSEHOLD_CLOUD_RUN_GATEWAY_SERVICE_ACCOUNT": (
            "household-api-gateway@policyengine-test.iam.gserviceaccount.com"
        ),
        "HOUSEHOLD_CLOUD_RUN_WORKER_SERVICE_ACCOUNT": (
            "household-api-worker@policyengine-test.iam.gserviceaccount.com"
        ),
        "ANALYTICS__ENABLED": "false",
        "USER_ANALYTICS_DB_CONNECTION_NAME": "project:region:db",
        "USER_ANALYTICS_DB_USERNAME": "analytics-user",
        "USER_ANALYTICS_DB_PASSWORD": "analytics@password,with,comma",
        "ANALYTICS__CLOUD_TASKS__PROJECT": "policyengine-test",
        "ANALYTICS__CLOUD_TASKS__LOCATION": "us-central1",
        "ANALYTICS__CLOUD_TASKS__QUEUE": "analytics-writes",
        "ANALYTICS__CLOUD_TASKS__TARGET_URL": (
            "https://writer.run.app/internal/analytics/calculate/write"
        ),
        "ANALYTICS__CLOUD_TASKS__SERVICE_ACCOUNT_EMAIL": (
            "tasks@policyengine-test.iam.gserviceaccount.com"
        ),
        "ANALYTICS__CLOUD_TASKS__OIDC_AUDIENCE": "https://writer.run.app",
    }

    result = subprocess.run(
        ["bash", ".github/scripts/cloud-run-deploy-failover.sh"],
        capture_output=True,
        env=env,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    log = log_path.read_text()
    assert "analytics_writer.Dockerfile" not in log
    assert (
        "gcloud run deploy household-api-staging-analytics-writer" not in log
    )
    assert "ANALYTICS__ENABLED: |-" in log
    # Unset observability knobs must be omitted so the package's clamped
    # defaults govern at runtime (platform and project are always set).
    assert "OBSERVABILITY_PLATFORM: |-" in log
    # GOOGLE_CLOUD_PROJECT is the runtime project here; the log sink must
    # fall back to the fixed dedicated project instead of drifting to it.
    assert (
        "OBSERVABILITY_GOOGLE_CLOUD_PROJECT: |-\n"
        "  policyengine-observability\n"
    ) in log
    assert "OBSERVABILITY_GOOGLE_CLOUD_LOG_NAME" not in log
    assert "OBSERVABILITY_LOG_DESTINATIONS" not in log
    assert "OBSERVABILITY_LOG_PROFILE" not in log
    assert "OBSERVABILITY_LOG_QUEUE_MAXSIZE" not in log
    assert "OBSERVABILITY_LOG_QUEUE_CLOSE_TIMEOUT_SECONDS" not in log
    assert "OBSERVABILITY_GOOGLE_WRITE_TIMEOUT_SECONDS" not in log
    assert "ANALYTICS__CLOUD_TASKS__QUEUE" not in log
    assert "USER_ANALYTICS_DB_CONNECTION_NAME" not in log
    assert "USER_ANALYTICS_DB_USERNAME" not in log
    assert "USER_ANALYTICS_DB_PASSWORD" not in log
    assert "AUTH0_ADDRESS_NO_DOMAIN" not in log
    assert "AUTH0_AUDIENCE_NO_DOMAIN" not in log
    assert "analytics@password,with,comma" not in log
    assert "gcloud run deploy household-api-staging-current-worker" in log
    assert "gcloud run deploy household-api-staging-gateway" in log
    assert (
        "--set-secrets=MODAL_TOKEN_ID="
        "household-api-staging-MODAL_TOKEN_ID:latest,"
        "MODAL_TOKEN_SECRET=household-api-staging-MODAL_TOKEN_SECRET:latest"
        in log
    )
    assert "modal-token,secret@example" not in log
    assert "gateway_url=https://household-api-staging-gateway.run.app" in (
        output_path.read_text()
    )
    assert "analytics_writer_url=" not in output_path.read_text()


def test_cloud_run_deploy_failover_accepts_gateway_public_url_and_ingress(
    tmp_path,
):
    log_path = tmp_path / "commands.log"
    output_path = tmp_path / "github-output.txt"
    _write_fake_uv(tmp_path, log_path)
    _write_fake_docker(tmp_path, log_path)
    _write_fake_gcloud(tmp_path, log_path)
    _write_fake_curl(tmp_path, log_path)

    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "UV_BIN": str(tmp_path / "uv"),
        "DOCKER_BIN": str(tmp_path / "docker"),
        "GCLOUD_BIN": str(tmp_path / "gcloud"),
        "CURL_BIN": str(tmp_path / "curl"),
        "GITHUB_OUTPUT": str(output_path),
        "GITHUB_SHA": "abc123",
        "MODAL_ENVIRONMENT": "main",
        "GOOGLE_CLOUD_PROJECT": "policyengine-test",
        "HOUSEHOLD_FAILOVER_MANIFEST_BUCKET": "manifest-bucket",
        "MODAL_TOKEN_ID": "modal-token-id@example",
        "MODAL_TOKEN_SECRET": "modal-token,secret@example",
        "HOUSEHOLD_CLOUD_RUN_GATEWAY_SERVICE_ACCOUNT": (
            "household-api-gateway@policyengine-test.iam.gserviceaccount.com"
        ),
        "HOUSEHOLD_CLOUD_RUN_WORKER_SERVICE_ACCOUNT": (
            "household-api-worker@policyengine-test.iam.gserviceaccount.com"
        ),
        "AUTH0_ADDRESS_NO_DOMAIN": "auth.example.com",
        "AUTH0_AUDIENCE_NO_DOMAIN": "api.example.com",
        "HOUSEHOLD_CLOUD_RUN_GATEWAY_INGRESS": (
            "internal-and-cloud-load-balancing"
        ),
        "HOUSEHOLD_CLOUD_RUN_GATEWAY_PUBLIC_URL": (
            "https://household.api.policyengine.org/"
        ),
    }

    result = subprocess.run(
        ["bash", ".github/scripts/cloud-run-deploy-failover.sh"],
        capture_output=True,
        env=env,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    log = log_path.read_text()
    assert (
        "gcloud run deploy household-api-production-analytics-writer"
        not in log
    )
    assert "gcloud run deploy household-api-production-gateway" in log
    assert "--ingress internal-and-cloud-load-balancing" in log
    assert (
        "curl -fsS https://household.api.policyengine.org/liveness_check"
        in log
    )
    assert "gateway_url=https://household.api.policyengine.org" in (
        output_path.read_text()
    )
    assert (
        "Cloud Run failover gateway public URL: "
        "https://household.api.policyengine.org" in result.stdout
    )


def test_cloud_run_deploy_failover_adds_secret_versions_only_for_changed_values(
    tmp_path,
):
    log_path = tmp_path / "commands.log"
    output_path = tmp_path / "github-output.txt"
    deploy_secret_values = {
        "MODAL_TOKEN_ID": "modal-token-id@example",
        "MODAL_TOKEN_SECRET": "modal-token,secret@example",
        "USER_ANALYTICS_DB_PASSWORD": "analytics@password,with,comma",
        "HOUSEHOLD_FAILOVER_SLACK_WEBHOOK_URL": "https://example.com/rotated",
    }
    # Every secret already stores the deploy value except the webhook,
    # which was rotated in the deploy environment.
    stored_secret_values = {
        f"household-api-staging-{key}": value
        for key, value in deploy_secret_values.items()
    }
    stored_secret_values[
        "household-api-staging-HOUSEHOLD_FAILOVER_SLACK_WEBHOOK_URL"
    ] = "https://example.com/previous"
    _write_fake_uv(tmp_path, log_path)
    _write_fake_docker(tmp_path, log_path)
    _write_fake_gcloud(tmp_path, log_path, stored_secret_values)
    _write_fake_curl(tmp_path, log_path)

    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "UV_BIN": str(tmp_path / "uv"),
        "DOCKER_BIN": str(tmp_path / "docker"),
        "GCLOUD_BIN": str(tmp_path / "gcloud"),
        "CURL_BIN": str(tmp_path / "curl"),
        "GITHUB_OUTPUT": str(output_path),
        "GITHUB_SHA": "abc123",
        "MODAL_ENVIRONMENT": "staging",
        "GOOGLE_CLOUD_PROJECT": "policyengine-test",
        "HOUSEHOLD_FAILOVER_MANIFEST_BUCKET": "manifest-bucket",
        "HOUSEHOLD_CLOUD_RUN_GATEWAY_SERVICE_ACCOUNT": (
            "household-api-gateway@policyengine-test.iam.gserviceaccount.com"
        ),
        "HOUSEHOLD_CLOUD_RUN_WORKER_SERVICE_ACCOUNT": (
            "household-api-worker@policyengine-test.iam.gserviceaccount.com"
        ),
        "HOUSEHOLD_ANALYTICS_WRITER_URL": (
            "https://household-api-staging-analytics-writer.run.app"
        ),
        "ANALYTICS__ENABLED": "true",
        "ANALYTICS__CLOUD_TASKS__PROJECT": "policyengine-test",
        "ANALYTICS__CLOUD_TASKS__LOCATION": "us-central1",
        "ANALYTICS__CLOUD_TASKS__QUEUE": "analytics-writes",
        "ANALYTICS__CLOUD_TASKS__SERVICE_ACCOUNT_EMAIL": (
            "tasks@policyengine-test.iam.gserviceaccount.com"
        ),
        **deploy_secret_values,
    }

    result = subprocess.run(
        ["bash", ".github/scripts/cloud-run-deploy-failover.sh"],
        capture_output=True,
        env=env,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    log = log_path.read_text()
    for key in deploy_secret_values:
        assert (
            "gcloud secrets versions access latest "
            f"--secret household-api-staging-{key}" in log
        )
    assert log.count("gcloud secrets versions add") == 1
    assert (
        "gcloud secrets versions add "
        "household-api-staging-HOUSEHOLD_FAILOVER_SLACK_WEBHOOK_URL" in log
    )
    assert (
        "household-api-staging-MODAL_TOKEN_ID: latest version already "
        "holds this value; not adding a version." in result.stdout
    )
    # Unchanged secrets stay bound through `:latest`, for both workers and
    # the gateway.
    assert (
        log.count(
            "--set-secrets=USER_ANALYTICS_DB_PASSWORD="
            "household-api-staging-USER_ANALYTICS_DB_PASSWORD:latest"
        )
        == 2
    )
    assert (
        "--set-secrets=MODAL_TOKEN_ID="
        "household-api-staging-MODAL_TOKEN_ID:latest,"
        "MODAL_TOKEN_SECRET=household-api-staging-MODAL_TOKEN_SECRET:latest,"
        "HOUSEHOLD_FAILOVER_SLACK_WEBHOOK_URL="
        "household-api-staging-HOUSEHOLD_FAILOVER_SLACK_WEBHOOK_URL:latest"
        in log
    )
    for value in [
        *deploy_secret_values.values(),
        "https://example.com/previous",
    ]:
        assert value not in log
        assert value not in result.stdout
        assert value not in result.stderr


def test_cloud_run_deploy_failover_adds_one_password_version_for_both_workers(
    tmp_path,
):
    # Both worker channels sync the same password secret. When its value
    # changed, the first worker adds one version and the second worker reads
    # that version back and adds nothing.
    log_path = tmp_path / "commands.log"
    output_path = tmp_path / "github-output.txt"
    password_secret = "household-api-staging-USER_ANALYTICS_DB_PASSWORD"
    _write_fake_uv(tmp_path, log_path)
    _write_fake_docker(tmp_path, log_path)
    _write_fake_gcloud(
        tmp_path,
        log_path,
        {
            password_secret: "previous-analytics-password",
            "household-api-staging-MODAL_TOKEN_ID": "modal-token-id@example",
            "household-api-staging-MODAL_TOKEN_SECRET": (
                "modal-token,secret@example"
            ),
        },
    )
    _write_fake_curl(tmp_path, log_path)

    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "UV_BIN": str(tmp_path / "uv"),
        "DOCKER_BIN": str(tmp_path / "docker"),
        "GCLOUD_BIN": str(tmp_path / "gcloud"),
        "CURL_BIN": str(tmp_path / "curl"),
        "GITHUB_OUTPUT": str(output_path),
        "GITHUB_SHA": "abc123",
        "MODAL_ENVIRONMENT": "staging",
        "GOOGLE_CLOUD_PROJECT": "policyengine-test",
        "HOUSEHOLD_FAILOVER_MANIFEST_BUCKET": "manifest-bucket",
        "HOUSEHOLD_CLOUD_RUN_GATEWAY_SERVICE_ACCOUNT": (
            "household-api-gateway@policyengine-test.iam.gserviceaccount.com"
        ),
        "HOUSEHOLD_CLOUD_RUN_WORKER_SERVICE_ACCOUNT": (
            "household-api-worker@policyengine-test.iam.gserviceaccount.com"
        ),
        "HOUSEHOLD_ANALYTICS_WRITER_URL": (
            "https://household-api-staging-analytics-writer.run.app"
        ),
        "ANALYTICS__ENABLED": "true",
        "ANALYTICS__CLOUD_TASKS__PROJECT": "policyengine-test",
        "ANALYTICS__CLOUD_TASKS__LOCATION": "us-central1",
        "ANALYTICS__CLOUD_TASKS__QUEUE": "analytics-writes",
        "ANALYTICS__CLOUD_TASKS__SERVICE_ACCOUNT_EMAIL": (
            "tasks@policyengine-test.iam.gserviceaccount.com"
        ),
        "MODAL_TOKEN_ID": "modal-token-id@example",
        "MODAL_TOKEN_SECRET": "modal-token,secret@example",
        "USER_ANALYTICS_DB_PASSWORD": "rotated-analytics-password",
        "HOUSEHOLD_FAILOVER_SLACK_WEBHOOK_URL": "",
    }

    result = subprocess.run(
        ["bash", ".github/scripts/cloud-run-deploy-failover.sh"],
        capture_output=True,
        env=env,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    log = log_path.read_text()
    assert (
        log.count(
            "gcloud secrets versions access latest "
            f"--secret {password_secret} --project policyengine-test"
        )
        == 2
    )
    assert log.count(f"gcloud secrets versions add {password_secret}") == 1
    assert log.count("gcloud secrets versions add") == 1
    assert (
        f"{password_secret}: deploy value differs from the latest version; "
        "adding a version." in result.stdout
    )
    assert (
        f"{password_secret}: latest version already holds this value; "
        "not adding a version." in result.stdout
    )
    assert "::warning::" not in result.stdout
    # Both workers still bind the password through `:latest`.
    assert (
        log.count(
            "--set-secrets=USER_ANALYTICS_DB_PASSWORD="
            f"{password_secret}:latest"
        )
        == 2
    )
    for value in [
        "previous-analytics-password",
        "rotated-analytics-password",
        "modal-token,secret@example",
    ]:
        assert value not in log
        assert value not in result.stdout
        assert value not in result.stderr


def test_cloud_run_deploy_failover_rejects_bad_probe_and_thread_config_upfront(
    tmp_path,
):
    log_path = tmp_path / "commands.log"
    _write_fake_uv(tmp_path, log_path)
    _write_fake_docker(tmp_path, log_path)
    _write_fake_gcloud(tmp_path, log_path)
    _write_fake_curl(tmp_path, log_path)

    base_env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "UV_BIN": str(tmp_path / "uv"),
        "DOCKER_BIN": str(tmp_path / "docker"),
        "GCLOUD_BIN": str(tmp_path / "gcloud"),
        "CURL_BIN": str(tmp_path / "curl"),
        "MODAL_ENVIRONMENT": "staging",
        "GOOGLE_CLOUD_PROJECT": "policyengine-test",
        "HOUSEHOLD_FAILOVER_MANIFEST_BUCKET": "manifest-bucket",
        "MODAL_TOKEN_ID": "modal-token-id",
        "MODAL_TOKEN_SECRET": "modal-token-secret",
        "HOUSEHOLD_CLOUD_RUN_GATEWAY_SERVICE_ACCOUNT": (
            "household-api-gateway@policyengine-test.iam.gserviceaccount.com"
        ),
        "HOUSEHOLD_CLOUD_RUN_WORKER_SERVICE_ACCOUNT": (
            "household-api-worker@policyengine-test.iam.gserviceaccount.com"
        ),
    }

    bad_threads = subprocess.run(
        ["bash", ".github/scripts/cloud-run-deploy-failover.sh"],
        capture_output=True,
        env={
            **base_env,
            "HOUSEHOLD_CLOUD_RUN_GATEWAY_CONCURRENCY": "32",
            "HOUSEHOLD_CLOUD_RUN_GATEWAY_THREADS": "32",
        },
        text=True,
    )
    assert bad_threads.returncode == 1
    assert "must be greater than" in bad_threads.stdout
    assert not log_path.exists()

    bad_probe = subprocess.run(
        ["bash", ".github/scripts/cloud-run-deploy-failover.sh"],
        capture_output=True,
        env={
            **base_env,
            "HOUSEHOLD_CLOUD_RUN_GATEWAY_LIVENESS_PERIOD_SECONDS": "10",
            "HOUSEHOLD_CLOUD_RUN_GATEWAY_LIVENESS_TIMEOUT_SECONDS": "20",
        },
        text=True,
    )
    assert bad_probe.returncode != 0
    assert (
        "--liveness-timeout-seconds must not exceed --liveness-period-seconds"
        in bad_probe.stderr
    )
    log = log_path.read_text()
    assert "docker " not in log
    assert "gcloud " not in log


def test_release_workflow_propagates_gateway_liveness_and_failover_vars():
    workflow = yaml.safe_load(
        Path(".github/workflows/deploy-staged.yml").read_text()
    )
    expected_vars = {
        "HOUSEHOLD_CLOUD_RUN_GATEWAY_THREADS",
        "HOUSEHOLD_CLOUD_RUN_GATEWAY_LIVENESS_PERIOD_SECONDS",
        "HOUSEHOLD_CLOUD_RUN_GATEWAY_LIVENESS_TIMEOUT_SECONDS",
        "HOUSEHOLD_CLOUD_RUN_GATEWAY_LIVENESS_FAILURE_THRESHOLD",
        "HOUSEHOLD_FAILOVER_MODAL_UNCONFIRMED_FAILURE_MIN_COUNT",
        "HOUSEHOLD_FAILOVER_MODAL_UNCONFIRMED_FAILURE_WINDOW_SECONDS",
        "HOUSEHOLD_FAILOVER_MODAL_SUSTAINED_FAILURE_SECONDS",
        "HOUSEHOLD_FAILOVER_MODAL_SUSTAINED_FAILURE_MIN_COUNT",
        "HOUSEHOLD_FAILOVER_READINESS_SATURATION_SECONDS",
        "HOUSEHOLD_FAILOVER_LIVENESS_SATURATION_SECONDS",
    }
    for job_name in (
        "deploy-cloud-run-staging",
        "deploy-cloud-run-production",
    ):
        steps = workflow["jobs"][job_name]["steps"]
        deploy_step = next(
            s
            for s in steps
            if s.get("name") == "Deploy Cloud Run failover services"
        )
        step_env = deploy_step["env"]
        for key in expected_vars:
            assert key in step_env, f"{key} missing from {job_name}"
            assert step_env[key] == f"${{{{ vars.{key} }}}}"


def test_gateway_start_script_reserves_probe_threads_and_peer_health_dir():
    script = Path("gcp/cloud_run/gateway_start.sh").read_text()
    assert 'WEB_CONCURRENCY="${WEB_CONCURRENCY:-1}"' in script
    assert 'THREADS="${WEB_THREADS:-40}"' in script
    assert "HOUSEHOLD_FAILOVER_HEALTH_STATE_DIR" in script


def _write_fake_uv(tmp_path: Path, log_path: Path) -> None:
    script = tmp_path / "uv"
    script.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
echo "uv $*" >> "{log_path}"

if [[ "${{1:-}}" == run && "${{2:-}}" == python && "${{3:-}}" == *cloud_run_apply_startup_probe.py && "$*" == *--validate-only* ]]; then
  shift 2
  exec "{sys.executable}" "$@"
fi

output_tsv=""
manifest_output=""
while [[ "$#" -gt 0 ]]; do
  case "$1" in
    --output-tsv)
      shift
      output_tsv="$1"
      ;;
    --manifest-output)
      shift
      manifest_output="$1"
      ;;
  esac
  shift || true
done

if [[ -n "${{output_tsv}}" ]]; then
  cat > "${{output_tsv}}" <<'EOF'
current	modal-current	{{"uk":"2.31.0","us":"1.0.0"}}
frontier	modal-frontier	{{"uk":"2.88.18","us":"2.0.0"}}
EOF
fi

if [[ -n "${{manifest_output}}" ]]; then
  printf '{{"schema_version":1}}\\n' > "${{manifest_output}}"
fi
"""
    )
    script.chmod(0o755)


def _write_fake_docker(tmp_path: Path, log_path: Path) -> None:
    script = tmp_path / "docker"
    script.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
echo "docker $*" >> "{log_path}"
"""
    )
    script.chmod(0o755)


def _write_fake_gcloud(
    tmp_path: Path,
    log_path: Path,
    stored_secret_values: dict[str, str] | None = None,
) -> None:
    # `secrets versions access latest` serves stored_secret_values by secret
    # name and fails like a missing version for any other secret. When
    # stored_secret_values is given (even empty), `secrets versions add`
    # also stores its --data-file bytes, so a later read in the same deploy
    # sees the version that the deploy added, as Secret Manager would.
    secret_store_dir = tmp_path / "secret-store"
    secret_store_dir.mkdir(exist_ok=True)
    for secret_name, stored_value in (stored_secret_values or {}).items():
        (secret_store_dir / secret_name).write_text(stored_value)
    record_added_versions = (
        "true" if stored_secret_values is not None else "false"
    )

    script = tmp_path / "gcloud"
    script.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
echo "gcloud $*" >> "{log_path}"

if [[ "{record_added_versions}" == true && "${{1:-}}" == secrets && "${{2:-}}" == versions && "${{3:-}}" == add ]]; then
  data_file=""
  previous_arg=""
  for arg in "$@"; do
    if [[ "${{previous_arg}}" == --data-file ]]; then
      data_file="${{arg}}"
    fi
    previous_arg="${{arg}}"
  done
  cp "${{data_file}}" "{secret_store_dir}/$4"
  exit 0
fi

if [[ "${{1:-}}" == secrets && "${{2:-}}" == versions && "${{3:-}}" == access ]]; then
  secret_name=""
  previous_arg=""
  for arg in "$@"; do
    if [[ "${{previous_arg}}" == --secret ]]; then
      secret_name="${{arg}}"
    fi
    previous_arg="${{arg}}"
  done
  stored_value_file="{secret_store_dir}/${{secret_name}}"
  if [[ -n "${{secret_name}}" && -f "${{stored_value_file}}" ]]; then
    cat "${{stored_value_file}}"
    exit 0
  fi
  echo "NOT_FOUND: secret version not found" >&2
  exit 1
fi

deploy_service=""
if [[ "${{1:-}}" == run && "${{2:-}}" == deploy ]]; then
  deploy_service="$3"
fi

for arg in "$@"; do
  if [[ "${{arg}}" == --env-vars-file=* ]]; then
    env_file="${{arg#--env-vars-file=}}"
    echo "env-vars-file ${{env_file}}" >> "{log_path}"
    cat "${{env_file}}" >> "{log_path}"
    if [[ -n "${{deploy_service}}" ]]; then
      cp "${{env_file}}" "{tmp_path}/${{deploy_service}}-env.yaml"
    fi
  fi
done

if [[ "$*" == artifacts\\ repositories\\ describe* ]]; then
  exit 0
fi

if [[ "$*" == run\\ services\\ describe* ]]; then
  service="$4"
  echo "https://${{service}}.run.app"
  exit 0
fi

exit 0
"""
    )
    script.chmod(0o755)


def _write_fake_curl(tmp_path: Path, log_path: Path) -> None:
    script = tmp_path / "curl"
    script.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
echo "curl $*" >> "{log_path}"
"""
    )
    script.chmod(0o755)
