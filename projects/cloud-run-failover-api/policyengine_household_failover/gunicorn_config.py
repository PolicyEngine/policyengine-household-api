"""Gunicorn settings for the gateway.

``gcp/cloud_run/gateway_start.sh`` passes this module to Gunicorn, which reads
it before the gateway itself is loaded. Keep it free of heavy imports.
"""

from __future__ import annotations

from typing import Any

# How long a stopping process may finish its open requests. The gateway gives
# up on a Modal call after 90 seconds by default, so a call that is already
# running when the drain starts can finish.
graceful_timeout = 95


def worker_exit(server: Any, worker: Any) -> None:
    """Let a process that asked for its own replacement end at once.

    Gunicorn calls this in the process that is ending, after its drain. An
    ordinary stop goes on as usual.
    """
    if not worker.booted:
        # The gateway never loaded. Importing it here would only fail again.
        return
    from policyengine_household_failover.cloud_run_gateway import (
        end_process_if_restarting,
    )

    end_process_if_restarting()
