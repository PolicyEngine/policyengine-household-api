# Modal Cloud Run Failover

Use this guidance when changing the Cloud Run gateway, Cloud Run fallback
workers, failover manifest, or GitHub Actions steps that keep Modal as primary
and Cloud Run as fallback.

## Architecture

Production traffic should enter through the Cloud Run gateway. The gateway
routes to Modal `current` and `frontier` workers while Modal is healthy. If
the Modal circuit for a channel opens, the gateway routes that channel to the
matching private Cloud Run fallback worker.

Cloud Run fallback workers are deployed for both active channels but use
`min-instances=0`. The production Cloud Run gateway uses `min-instances=1`;
the staging gateway uses `min-instances=0`, because only the release
workflow's checks and occasional manual requests call it.

The fallback manifest is separate from the strict Modal release manifest and is
stored in GCS. It records each active channel's Modal worker app name, Cloud
Run worker URL, package versions, and analytics migration metadata. The Cloud
Run gateway must be able to resolve `current`, `frontier`, and exact US/UK
package version requests without reading Modal state at request time.

## Health And Failover

Do not poll Modal's public status page during normal healthy operation. The
gateway should check `https://status.modal.com/index.json` only after local
Modal failure evidence opens or is about to open the circuit.

Use this circuit policy unless a PR explicitly changes it:

- Probe active Modal workers directly by channel.
- Treat a channel as a fallback candidate after elevated local Modal failure
  evidence crosses the configured sliding-window threshold. Defaults are 10
  Modal failures, a 50% failure rate, and a 60-second window.
- Open the channel circuit only when the independent Modal canary also fails.
- Deploy the Modal canary with the Modal release pathway. It must stay tiny:
  no household API imports, country packages, Cloud SQL, GCS, Auth0,
  analytics, or secrets.
- Keep Modal request and probe timeouts separate. Request timeouts should be
  long enough for healthy but loaded calculations; probe timeouts should stay
  short so recovery checks do not consume request capacity.
- Do not open the circuit for ordinary Flask response status codes from the
  household API, including app-level 500 responses.
- When local failure evidence crosses the threshold or the circuit opens, fetch
  Modal status JSON at most once per minute as corroborating evidence; never
  make that status page a hard dependency.
- Keep probing Modal after failover. Close the circuit only after the minimum
  open window elapses and repeated recovery checks pass. A recovery check must
  pass both the independent Modal canary and the channel's direct Modal worker
  health probe.

When neither Modal nor the Cloud Run fallback worker can serve a request, the
gateway returns HTTP `503 Service Unavailable`, includes `Retry-After: 10`,
and returns JSON with code `backend_unavailable`. Do not invent custom HTTP
status codes such as 529.

### Stuck Modal calls

Each gateway process has 32 slots for Modal calls, and a call that never
returns keeps its slot. The gateway gives up on a call after 90 seconds. If the
call is still running 300 seconds after that, it counts as stuck. Modal ends a
call that has run for 300 seconds, so a healthy call that starts within the
first 90 seconds is not counted. Modal's limit leaves out the wait for a
container, so a healthy call that starts later can count as stuck until it
ends. That is accepted. Waiting longer would delay recovery in a real outage,
and a needless restart lets open requests finish while the other process
serves. Keep `MODAL_STUCK_SECONDS` in `cloud_run_gateway.py` at least as long
as `timeout` in `worker_app.py`; a test checks this.

When eight calls are stuck, the process replaces itself at the next Modal
failure or full pool, unless a circuit is open and in use: the failing
channel's, or another channel's that had a request in the last 300 seconds. A
new process would send that channel's requests to Modal again. An idle channel
does not count, because a circuit closes only when its channel gets requests.
A fallback request counts when it starts and when it ends, so one that runs for
more than 300 seconds looks idle until its answer arrives.
While one channel uses its backup, another that keeps failing too slowly to
open its own circuit waits for the restart.
The event `gateway_process_restarting` has a `stuck_calls` count. It is logged
at INFO level and sent to Slack like the other failover events. Gunicorn then
logs that the worker `exited with code 1`.

- The process stops taking new connections and Gunicorn starts its drain. Open
  requests get up to 95 seconds (`graceful_timeout` in `gunicorn_config.py`).
  A Modal call already running then can finish, at the default 90-second limit.
  A fallback worker's answer is cut off if it needs longer.
- A request that was still waiting for a thread is not sent to Modal any more.
  It gets the usual 503 with `Retry-After` at once, or the fallback worker's
  answer if its channel is using that. It is cut off if no thread becomes free
  during the drain, or if the fallback worker's answer isn't ready when the
  drain ends.
- An idle keep-alive connection can stretch the drain to the full 95 seconds,
  even with no request left to finish.
- The process ends when the drain is over, because `worker_exit` in
  `gunicorn_config.py` ends it. Without that, Python would wait for the stuck
  calls. It first waits up to 5 seconds if the Slack alert is still being
  sent. A 110-second timer is the last resort.
- The other process serves alone until Gunicorn has started the replacement.
  Each process decides for itself, so both can restart at the same time. New
  requests then wait for the first replacement: up to 95 seconds, plus up to 5
  for a slow alert and its start.
- From the eighth hang, budget 90 + 300 + 95 = 485 seconds to give up, count
  the calls as stuck and drain. Add the time to the next failed request, up to
  5 seconds for a slow alert, and the start of the new process. There is no
  upper limit if traffic pauses or an open circuit stays in use.
- If calls keep hanging, the replacement can restart too, but not within 390
  seconds of its first call.
- The new process starts with both circuits closed and with rate limit counts
  at zero. If an idle channel was on its fallback worker, its next requests go
  to Modal until enough of them fail again.
- The new process has lost the last good failover manifest. Until it has read
  the manifest from Google Cloud Storage, it answers with a 503.

Health probes and the canary work differently. The gateway stops waiting for
each at its own timeout (5 seconds by default), so a hung one gives its probe
slot back and an open circuit can close once Modal answers again. This ends only
the local wait: a call that has reached Modal may go on running there.

Probes use the same Modal connection as requests. If that connection is dead,
an open circuit stays open, and the process stays on the backup without a
restart while the channel gets requests.

Do not put a deadline like that on requests. Modal's client keeps using a
connection that has gone silent, so later calls on it would hang too, and with
no call left running the process would not be replaced.

## Deployment Workflow

Mirror the existing staged Modal release pathway:

1. Run the existing lint and test jobs.
2. Resolve Modal release config.
3. Deploy the Modal workers and canary to staging.
4. Deploy staging Cloud Run fallback workers and gateway from the active Modal
   staging manifest.
5. Run normal Modal-backend and forced-fallback tests through the Cloud Run
   gateway.
6. Deploy the Modal workers and canary to production.
7. Deploy production Cloud Run fallback workers and gateway from the active
   Modal production manifest.
8. Smoke-check production Cloud Run gateway health.

Stop retired Modal worker apps only after the corresponding Cloud Run failover
manifest has been refreshed (after steps 4 and 7), not during the Modal deploy.
Stopping them earlier would leave the failover gateway's stored GCS manifest
pointing a channel at a stopped Modal app until the Cloud Run deploy refreshes
it. The release workflow enforces this by setting `HOUSEHOLD_DEFER_MODAL_CLEANUP`
on the Modal deploy jobs and running cleanup in dedicated
`cleanup-modal-staging` and `cleanup-modal-production` jobs that depend on the
matching Cloud Run deploy.

Do not add App Engine deployment, App Engine traffic promotion, or DNS cutover
to this workflow. Public-domain traffic changes are separate infrastructure
operations.

The Cloud Run deploy wrapper is
`.github/scripts/cloud-run-deploy-failover.sh`. It reads Modal channel
metadata through `.github/scripts/cloud_run_failover_channels.py`, deploys
private `current` and `frontier` Cloud Run workers with `min-instances=0`,
uploads the GCS failover manifest, then deploys the public gateway with
`HOUSEHOLD_CLOUD_RUN_GATEWAY_MIN_INSTANCES` instances, default `1`. The
staging deploy job sets it to `0`.

Default Cloud Run concurrency should support at least 25 concurrent household
requests. Keep gateway container workers, gateway Cloud Run concurrency,
worker container threads, and worker Cloud Run concurrency aligned; otherwise
Cloud Run may send more concurrent requests to a container than Gunicorn can
serve. Load-test at least 25 concurrent requests through the Cloud Run gateway
before DNS cutover or any production traffic migration. Use
`.github/scripts/cloud_run_gateway_load_test.py` against the deployed gateway
URL for this pre-cutover check. For a local isolated testing deployment, use
`.github/scripts/cloud-run-testing-deploy-and-load-test.sh`; it deploys a
testing namespace, smoke-checks the gateway, and runs the load-test harness.

## Per-caller rate limits

The gateway applies the household API's request rate limits per caller
before forwarding requests (`policyengine_household_failover/rate_limits.py`;
limits and settings are listed in `projects/cloud-run-failover-api/README.md`).
It sets `gateway_rate_limited` only on requests it counted against a rule,
or on every request when its limits are turned off, and the household app
skips its own Flask-Limiter limits for marked requests, because workers
replay every caller's request from `127.0.0.1`. Unmarked requests keep the
app's limits: workers deployed before the gateway stay limited, and a
request the gateway's route matching misses is still limited by the worker.
The gateway also rejects decoded paths containing `?`, `#` or control
characters, which workers would route to a different view.

- Keep the gateway's route rules in step with the `@limiter.limit`
  decorators in `policyengine_household_api.api`.
- The load test sends every request with one Auth0 client's token, so it is
  rejected after 60 calculate requests per minute per gateway process. The
  disposable testing deploy sets `HOUSEHOLD_FAILOVER_RATE_LIMIT_ENABLED=false`
  when it deploys; with `--skip-deploy`, or against the staging or production
  gateway, keep the request count under the limit or deploy that gateway with
  the variable set to `false` first.
- `HOUSEHOLD_FAILOVER_TRUSTED_PROXY_COUNT` must match the proxies in front of
  the gateway, or client IPs are read from the wrong `X-Forwarded-For` entry.
  Behind a load balancer, also restrict gateway ingress to the load balancer
  (`HOUSEHOLD_CLOUD_RUN_GATEWAY_INGRESS`); otherwise callers can reach the
  `run.app` URL directly and choose the entry that is read.

Do not recursively `chown` the Cloud Run worker virtualenv at `/opt/venv`.
The runtime user only needs read and execute access to run Python and installed
console scripts. Keep `/opt/venv` root-owned, set `PYTHONDONTWRITEBYTECODE=1`,
and only `chown` paths the app must write to. Recursive ownership rewrites over
the worker virtualenv are very slow in Docker Desktop because the venv contains
tens of thousands of files.

Pass non-secret Cloud Run configuration with `--env-vars-file`. Sync secret
values to Secret Manager and bind them with `--set-secrets`; do not pass raw
secret values through `--set-env-vars` or delimiter-joined command arguments.

Secret Manager bills every enabled or disabled secret version, so the sync
adds a version only when the deploy value differs from the version that
`<secret>:latest` resolves to. It reads that version with
`gcloud secrets versions access latest` and compares bytes through a pipe
into `cmp`, so the stored value never reaches disk or the job log. Only a
successful read whose bytes match exactly skips the add; do not compare
through `$(...)`, which strips trailing newlines. A secret the sync has just
created gets its first version without a read. If the read fails for an
existing secret (no versions, latest version disabled or destroyed, or the
deploy account lacks `secretmanager.versions.access`), the sync still adds a
version so the deploy keeps working, and prints a workflow warning, because
that path adds a billed version on every deploy. Services keep binding
`<secret>:latest`.

The gateway can send best-effort Slack alerts for failover lifecycle events.
Set `HOUSEHOLD_FAILOVER_SLACK_WEBHOOK_URL` in the deploy environment to sync it
to Secret Manager and bind it only to the public gateway service. Do not pass
the webhook URL as a raw env var or expose it to fallback workers. Optional
non-secret tuning knobs are `HOUSEHOLD_FAILOVER_SLACK_TIMEOUT_SECONDS` and
`HOUSEHOLD_FAILOVER_SLACK_COOLDOWN_SECONDS`. Slack delivery must never block or
fail household API routing.

IAM is one-time infrastructure setup and must stay outside the release
workflow. The Cloud Run deploy wrapper should not call
`add-iam-policy-binding` or otherwise grant roles. Configure these bindings
through one-time setup or IaC before deployment:

- the GitHub deployment service account needs `roles/storage.objectAdmin` on
  the manifest bucket so the workflow can upload manifests
- the GitHub deployment service account needs
  `roles/secretmanager.secretAccessor` on the secrets it syncs so it can
  compare the deploy value with the latest version before adding one
- the gateway runtime service account needs `roles/storage.objectViewer` on
  the manifest bucket so runtime manifest reads work with least privilege
- gateway and worker runtime service accounts need
  `roles/secretmanager.secretAccessor` on the Secret Manager secrets they mount
- the gateway runtime service account needs `roles/run.invoker` on the private
  worker services it calls
- the worker runtime service account needs `roles/cloudsql.client` so it can
  reach the analytics database through the Cloud SQL Python connector

The deploy wrapper requires `HOUSEHOLD_CLOUD_RUN_GATEWAY_SERVICE_ACCOUNT` and
`HOUSEHOLD_CLOUD_RUN_WORKER_SERVICE_ACCOUNT`; it does not fall back to the
Compute Engine default service account, so a public deploy fails loudly when a
provisioned runtime service account is missing. The disposable testing deploy
script may default these to the compute SA for throwaway namespaces.

The release workflow should deploy images, services, secret versions, and
manifests; it should not mutate IAM on every run.

## Testing Expectations

When changing this system, include focused tests for:

- failover manifest validation and exact-version resolution
- Modal circuit candidate transitions after the sliding-window threshold
- Modal canary failure being required before fallback opens
- Modal canary success preventing fallback even after the threshold is crossed
- open-circuit recovery requiring repeated canary and Modal worker health
  successes
- app-level 4xx/5xx responses not opening the Modal circuit
- Modal platform failures routing to Cloud Run fallback
- `503` fallback exhaustion responses including `Retry-After`
- Modal status JSON being fetched only after elevated local failure evidence
- Cloud Run deploy scripts with stubbed `gcloud`, `docker`, and manifest files
- deployed tests for normal Modal-primary routing and forced Cloud Run fallback
- a 25-concurrent-request load test against the Cloud Run gateway before any
  production traffic cutover

## Analytics writer ownership

The Cloud Run analytics writer is not part of the failover deploy: it deploys
in its own workflow job (`.github/scripts/cloud-run-deploy-analytics.sh`)
before either integration-test lane, and the failover deploy consumes the
deployed writer URL via `HOUSEHOLD_ANALYTICS_WRITER_URL`. Analytics database
migrations run first in the dedicated `migrate-analytics-db` jobs.

## Startup probes

Every Cloud Run service (gateway, workers, analytics writer) deploys with an
HTTP startup probe against `/liveness_check`, applied by
`cloud_run_apply_startup_probe.py` via a describe/patch/replace round trip.
A revision whose app cannot serve HTTP fails its own deploy job; do not
remove the probes in favor of the default TCP port check.
