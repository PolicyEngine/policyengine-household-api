#!/usr/bin/env python3
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import yaml


def main() -> int:
    args = _parse_args()
    if args.validate_only:
        return 0
    service = yaml.safe_load(args.input_yaml.read_text())
    apply_startup_probe(
        service,
        path=args.path,
        period_seconds=args.period_seconds,
        timeout_seconds=args.timeout_seconds,
        failure_threshold=args.failure_threshold,
        initial_delay_seconds=args.initial_delay_seconds,
    )
    if args.liveness_path:
        apply_liveness_probe(
            service,
            path=args.liveness_path,
            period_seconds=args.liveness_period_seconds,
            timeout_seconds=args.liveness_timeout_seconds,
            failure_threshold=args.liveness_failure_threshold,
            initial_delay_seconds=args.liveness_initial_delay_seconds,
        )
    args.output_yaml.write_text(
        yaml.safe_dump(service, sort_keys=False),
    )
    return 0


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Apply an HTTP startup probe (and optional HTTP liveness probe) "
            "to Cloud Run service YAML."
        ),
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="Validate probe parameters and exit without reading or writing YAML.",
    )
    parser.add_argument(
        "--input-yaml",
        type=Path,
        default=None,
        help="Cloud Run service YAML exported with `gcloud run services describe --format export`.",
    )
    parser.add_argument(
        "--output-yaml",
        type=Path,
        default=None,
        help="Path to write the patched Cloud Run service YAML.",
    )
    parser.add_argument(
        "--path",
        default="/liveness_check",
        help="HTTP path the startup probe requests.",
    )
    parser.add_argument(
        "--period-seconds",
        type=int,
        required=True,
        help="Seconds between startup probe attempts.",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=int,
        required=True,
        help="Seconds before a single probe attempt times out.",
    )
    parser.add_argument(
        "--failure-threshold",
        type=int,
        required=True,
        help="Consecutive probe failures before the revision is marked failed.",
    )
    parser.add_argument(
        "--initial-delay-seconds",
        type=int,
        default=0,
        help="Seconds to wait before the first probe attempt.",
    )
    parser.add_argument(
        "--liveness-path",
        default=None,
        help="Optional HTTP path for a Cloud Run livenessProbe.",
    )
    parser.add_argument(
        "--liveness-period-seconds",
        type=int,
        default=30,
        help="Seconds between liveness probe attempts (1-3600).",
    )
    parser.add_argument(
        "--liveness-timeout-seconds",
        type=int,
        default=5,
        help="Seconds before a liveness probe attempt times out (1-3600, <= period).",
    )
    parser.add_argument(
        "--liveness-failure-threshold",
        type=int,
        default=3,
        help="Consecutive liveness probe failures before container restart (>= 1).",
    )
    parser.add_argument(
        "--liveness-initial-delay-seconds",
        type=int,
        default=0,
        help="Seconds to wait after startup before the first liveness probe (0-3600).",
    )
    args = parser.parse_args()
    if not args.validate_only and (
        args.input_yaml is None or args.output_yaml is None
    ):
        raise SystemExit(
            "--input-yaml and --output-yaml are required unless --validate-only is set"
        )
    for option_name, value in (
        ("--period-seconds", args.period_seconds),
        ("--timeout-seconds", args.timeout_seconds),
        ("--failure-threshold", args.failure_threshold),
    ):
        if value <= 0:
            raise SystemExit(f"{option_name} must be a positive integer")
    if args.initial_delay_seconds < 0:
        raise SystemExit("--initial-delay-seconds must not be negative")
    if args.liveness_path:
        if not 1 <= args.liveness_period_seconds <= 3600:
            raise SystemExit(
                "--liveness-period-seconds must be between 1 and 3600"
            )
        if not 1 <= args.liveness_timeout_seconds <= 3600:
            raise SystemExit(
                "--liveness-timeout-seconds must be between 1 and 3600"
            )
        if args.liveness_timeout_seconds > args.liveness_period_seconds:
            raise SystemExit(
                "--liveness-timeout-seconds must not exceed "
                "--liveness-period-seconds"
            )
        if args.liveness_failure_threshold < 1:
            raise SystemExit(
                "--liveness-failure-threshold must be a positive integer"
            )
        if not 0 <= args.liveness_initial_delay_seconds <= 3600:
            raise SystemExit(
                "--liveness-initial-delay-seconds must be between 0 and 3600"
            )
    return args


def _first_container(service: dict[str, Any]) -> dict[str, Any]:
    containers = (
        service.setdefault("spec", {})
        .setdefault("template", {})
        .setdefault("spec", {})
        .setdefault("containers", [{}])
    )
    if not isinstance(containers, list) or not containers:
        raise SystemExit(
            "spec.template.spec.containers must be a non-empty list"
        )
    return containers[0]


def apply_startup_probe(
    service: dict[str, Any],
    *,
    path: str,
    period_seconds: int,
    timeout_seconds: int,
    failure_threshold: int,
    initial_delay_seconds: int = 0,
) -> None:
    _first_container(service)["startupProbe"] = {
        "httpGet": {"path": path},
        "initialDelaySeconds": initial_delay_seconds,
        "periodSeconds": period_seconds,
        "timeoutSeconds": timeout_seconds,
        "failureThreshold": failure_threshold,
    }


def apply_liveness_probe(
    service: dict[str, Any],
    *,
    path: str,
    period_seconds: int,
    timeout_seconds: int,
    failure_threshold: int,
    initial_delay_seconds: int = 0,
) -> None:
    _first_container(service)["livenessProbe"] = {
        "httpGet": {"path": path},
        "initialDelaySeconds": initial_delay_seconds,
        "periodSeconds": period_seconds,
        "timeoutSeconds": timeout_seconds,
        "failureThreshold": failure_threshold,
    }


if __name__ == "__main__":
    raise SystemExit(main())
