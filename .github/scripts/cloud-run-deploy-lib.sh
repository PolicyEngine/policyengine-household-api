# Shared helpers for Cloud Run deploy scripts. Source this file; do not run it.
#
# Callers must set (or accept the defaults for) the globals these functions
# read: project, region, repository, environment, service_prefix,
# secret_prefix, and the *_bin binaries below.

curl_bin="${CURL_BIN:-curl}"
docker_bin="${DOCKER_BIN:-docker}"
gcloud_bin="${GCLOUD_BIN:-gcloud}"
uv_bin="${UV_BIN:-uv}"
output_file="${GITHUB_OUTPUT:-}"

startup_probe_script="${CLOUD_RUN_STARTUP_PROBE_SCRIPT:-.github/scripts/cloud_run_apply_startup_probe.py}"

require_env() {
  local missing=()
  for key in "$@"; do
    if [ -z "${!key:-}" ]; then
      missing+=("$key")
    fi
  done
  if [ "${#missing[@]}" -gt 0 ]; then
    echo "::error::Missing required environment variable(s): ${missing[*]}"
    exit 1
  fi
}

is_truthy() {
  case "${1:-}" in
    1 | true | True | TRUE | yes | Yes | YES)
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

require_analytics_cloud_tasks_env() {
  if ! is_truthy "${ANALYTICS__ENABLED:-false}"; then
    return
  fi

  require_env \
    ANALYTICS__CLOUD_TASKS__PROJECT \
    ANALYTICS__CLOUD_TASKS__LOCATION \
    ANALYTICS__CLOUD_TASKS__QUEUE \
    ANALYTICS__CLOUD_TASKS__SERVICE_ACCOUNT_EMAIL
}

cloud_run_environment() {
  if [ -n "${HOUSEHOLD_CLOUD_RUN_ENVIRONMENT:-}" ]; then
    printf '%s\n' "${HOUSEHOLD_CLOUD_RUN_ENVIRONMENT}"
  elif [ "${MODAL_ENVIRONMENT}" = "main" ]; then
    printf '%s\n' "production"
  else
    printf '%s\n' "${MODAL_ENVIRONMENT}"
  fi
}

append_env_if_set() {
  local env_file="${1:?env file is required}"
  local key="${2:?env key is required}"
  if [ -n "${!key:-}" ]; then
    append_env_value "${env_file}" "${key}" "${!key}"
  fi
}

append_env_value() {
  local env_file="${1:?env file is required}"
  local key="${2:?env key is required}"
  local value="${3:-}"
  local line

  printf '%s: |-\n' "${key}" >> "${env_file}"
  while IFS= read -r line || [ -n "${line}" ]; do
    printf '  %s\n' "${line}" >> "${env_file}"
  done <<EOF
${value}
EOF
}

append_observability_env() {
  local env_file="${1:?env file is required}"
  # The log sink is a fixed dedicated project; it must not drift with the
  # runtime project when the deploy env omits an explicit override.
  local observability_project="${OBSERVABILITY_GOOGLE_CLOUD_PROJECT:-policyengine-observability}"

  append_env_value "${env_file}" OBSERVABILITY_ENVIRONMENT "${environment}"
  append_env_value "${env_file}" OBSERVABILITY_PLATFORM "google_cloud_run"
  append_env_value "${env_file}" OBSERVABILITY_GOOGLE_CLOUD_PROJECT "${observability_project}"
  append_env_if_set "${env_file}" OBSERVABILITY_ENABLED
  append_env_if_set "${env_file}" OBSERVABILITY_LOG_DESTINATIONS
  append_env_if_set "${env_file}" OBSERVABILITY_LOG_PROFILE
  append_env_if_set "${env_file}" OBSERVABILITY_LOG_QUEUE_MAXSIZE
  append_env_if_set "${env_file}" OBSERVABILITY_LOG_QUEUE_CLOSE_TIMEOUT_SECONDS
  append_env_if_set "${env_file}" OBSERVABILITY_GOOGLE_CLOUD_LOG_NAME
  append_env_if_set "${env_file}" OBSERVABILITY_GOOGLE_WRITE_TIMEOUT_SECONDS
  append_env_if_set "${env_file}" OBSERVABILITY_REQUEST_LOGS_ENABLED
  append_env_if_set "${env_file}" OBSERVABILITY_LOG_RAW_IP
}

env_args_from_file() {
  local env_file="${1:?env file is required}"
  if [ ! -s "${env_file}" ]; then
    return
  fi
  printf '%s\n' "--env-vars-file=${env_file}"
}

latest_secret_version_matches_file() {
  # Compares the version that `<secret>:latest` resolves to with the bytes in
  # the given file. Returns 0 when they are identical, 1 when they differ,
  # and 2 when that version could not be read or compared (no versions,
  # latest version disabled or destroyed, missing
  # `secretmanager.versions.access`). A match requires gcloud to exit 0, so
  # partial output from a failed read never counts as a match.
  #
  # The stored value only goes through a pipe into `cmp`; it is never
  # written to disk, and gcloud's error output is discarded. Call this in a
  # condition or `||` list so `set -e` does not exit on a non-zero status.
  local secret_name="${1:?secret name is required}"
  local value_file="${2:?value file is required}"
  local pipe_statuses

  "${gcloud_bin}" secrets versions access latest \
    --secret "${secret_name}" \
    --project "${project}" 2>/dev/null |
    {
      cmp_status=0
      cmp -s - "${value_file}" || cmp_status=$?
      # `cmp` stops reading at the first differing byte. Read the rest so
      # gcloud never writes into a closed pipe; that keeps gcloud's exit
      # status a reliable signal of whether the read itself worked.
      cat >/dev/null
      exit "${cmp_status}"
    }
  pipe_statuses=("${PIPESTATUS[@]}")

  if [ "${pipe_statuses[0]}" -ne 0 ]; then
    return 2
  fi
  case "${pipe_statuses[1]}" in
    0 | 1)
      return "${pipe_statuses[1]}"
      ;;
    *)
      return 2
      ;;
  esac
}

sync_secret_if_set() {
  local secrets_file="${1:?secrets file is required}"
  local key="${2:?secret env key is required}"
  local secret_override_key="HOUSEHOLD_CLOUD_RUN_SECRET_${key}"
  local secret_override_value="${!secret_override_key:-}"
  local secret_name="${secret_override_value:-${secret_prefix}-${key}}"
  local secret_value_file
  local secret_created=0
  local compare_status=0

  if [ -z "${!key:-}" ]; then
    return
  fi

  if ! "${gcloud_bin}" secrets describe "${secret_name}" \
    --project "${project}" >/dev/null 2>&1; then
    "${gcloud_bin}" secrets create "${secret_name}" \
      --project "${project}" \
      --replication-policy automatic \
      --quiet
    secret_created=1
  fi

  secret_value_file="$(mktemp)"
  chmod 600 "${secret_value_file}"
  printf '%s' "${!key}" > "${secret_value_file}"
  # Secret Manager bills every enabled or disabled version, so only add a
  # version when the deploy value differs from what `:latest` serves today.
  # A secret created just above has no versions, so there is nothing to
  # compare with.
  if [ "${secret_created}" -eq 1 ]; then
    compare_status=1
    echo "Secret Manager secret ${secret_name}: created the secret; adding its first version."
  else
    latest_secret_version_matches_file \
      "${secret_name}" "${secret_value_file}" || compare_status=$?
    case "${compare_status}" in
      0)
        echo "Secret Manager secret ${secret_name}: latest version already holds this value; not adding a version."
        ;;
      1)
        echo "Secret Manager secret ${secret_name}: deploy value differs from the latest version; adding a version."
        ;;
      *)
        # Adding a version keeps the deploy working, but this path adds a
        # billed version on every deploy, so make it visible in the run.
        echo "::warning::Secret Manager secret ${secret_name}: could not read the latest version to compare with the deploy value (no versions, latest version disabled or destroyed, or the deploy account lacks secretmanager.versions.access); adding a version."
        ;;
    esac
  fi
  if [ "${compare_status}" -ne 0 ] &&
    ! "${gcloud_bin}" secrets versions add "${secret_name}" \
      --project "${project}" \
      --data-file "${secret_value_file}" >/dev/null; then
    rm -f "${secret_value_file}"
    return 1
  fi
  rm -f "${secret_value_file}"

  printf '%s=%s:latest\n' "${key}" "${secret_name}" >> "${secrets_file}"
}

secret_args_from_file() {
  local secrets_file="${1:?secrets file is required}"
  local joined=""
  local line

  if [ ! -s "${secrets_file}" ]; then
    return
  fi

  while IFS= read -r line; do
    if [ -z "${joined}" ]; then
      joined="${line}"
    else
      joined="${joined},${line}"
    fi
  done < "${secrets_file}"
  printf '%s\n' "--set-secrets=${joined}"
}

service_name() {
  local role="${1:?role is required}"
  local channel="${2:-}"
  if [ -n "${channel}" ]; then
    printf '%s-%s-%s\n' "${service_prefix}" "${channel}" "${role}"
  else
    printf '%s-%s\n' "${service_prefix}" "${role}"
  fi
}

github_output() {
  if [ -n "${output_file}" ]; then
    printf '%s=%s\n' "$1" "$2" >> "${output_file}"
  fi
}

deploy_run_service() {
  "$@"
}

configure_artifact_registry() {
  "${gcloud_bin}" auth configure-docker "${artifact_host}" --quiet
  if ! "${gcloud_bin}" artifacts repositories describe "${repository}" \
    --location "${region}" \
    --project "${project}" >/dev/null 2>&1; then
    "${gcloud_bin}" artifacts repositories create "${repository}" \
      --location "${region}" \
      --project "${project}" \
      --repository-format docker \
      --description "PolicyEngine household API Cloud Run images" \
      --quiet
  fi
}

apply_startup_probe() {
  # Ensure the service only reports ready once it actually serves HTTP.
  # `gcloud run deploy` alone passes on a TCP port check, which gunicorn's
  # master satisfies before workers finish booting — a crash-looping app can
  # deploy "successfully" without this. `services replace` waits for the new
  # revision to become ready, so a failing probe fails this deploy script.
  # Optional arguments 5-8 also attach an HTTP livenessProbe in the same
  # service replace round-trip so Cloud Run recycles a wedged container.
  local service="${1:?service is required}"
  local period_seconds="${2:?period seconds is required}"
  local timeout_seconds="${3:?timeout seconds is required}"
  local failure_threshold="${4:?failure threshold is required}"
  local liveness_path="${5:-}"
  local liveness_period_seconds="${6:-}"
  local liveness_timeout_seconds="${7:-}"
  local liveness_failure_threshold="${8:-}"
  local service_yaml
  local probe_args

  service_yaml="$(mktemp)"
  "${gcloud_bin}" run services describe "${service}" \
    --region "${region}" \
    --project "${project}" \
    --format export > "${service_yaml}"
  probe_args=(
    --input-yaml "${service_yaml}"
    --output-yaml "${service_yaml}"
    --path /liveness_check
    --period-seconds "${period_seconds}"
    --timeout-seconds "${timeout_seconds}"
    --failure-threshold "${failure_threshold}"
  )
  if [ -n "${liveness_path}" ]; then
    probe_args+=(
      --liveness-path "${liveness_path}"
      --liveness-period-seconds "${liveness_period_seconds}"
      --liveness-timeout-seconds "${liveness_timeout_seconds}"
      --liveness-failure-threshold "${liveness_failure_threshold}"
    )
  fi
  "${uv_bin}" run python "${startup_probe_script}" "${probe_args[@]}"
  "${gcloud_bin}" run services replace "${service_yaml}" \
    --region "${region}" \
    --project "${project}" \
    --quiet
  rm -f "${service_yaml}"
}
