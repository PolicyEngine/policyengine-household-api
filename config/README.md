# Configuration Directory

This directory contains configuration files for the PolicyEngine Household API.

## Current Implementation Status

The application uses a shared `ConfigLoader` class that supports hierarchical
configuration loading. Some low-level runtime settings continue to read
environment variables directly.

## Configuration Priority

The `ConfigLoader` loads configuration from multiple sources in the following priority order (highest to lowest):

1. **Environment Variables** - Override everything
2. **Mounted Config File** - External configuration file (via `CONFIG_FILE` env var)
3. **Default Config** - Baked into the Docker image at `/app/config/default.yaml`

Environment variables always win, allowing you to override specific settings without changing config files.

## Files in this Directory

- `default.yaml` - Default configuration for local development (currently mostly empty/commented)
- `production.yaml.example` - Example production configuration
- `development.yaml.example` - Example development configuration  
- `local.yaml.example` - Example for fully local runs without external dependencies
- `example_values.env` - Example environment variables that can be programmatically read into a config template to allow the storing of sensitive values in a separate file; this will be covered later

## Configuration Methods

### Method 1: Environment Variables (Highest Priority)

Environment variables override all other configuration sources. They work in two ways:

#### Explicit Mapping
Pre-defined environment variables that map to specific config paths:

```bash
# Database configuration
USER_ANALYTICS_DB_CONNECTION_NAME=my-connection
USER_ANALYTICS_DB_USERNAME=myuser
USER_ANALYTICS_DB_PASSWORD=secret

# Auth configuration
AUTH0_ADDRESS_NO_DOMAIN=my-auth0-domain
AUTH0_AUDIENCE_NO_DOMAIN=my-audience

# Debug mode
FLASK_DEBUG=1

# Server configuration
PORT=8080
```

#### Double Underscore Notation
Any environment variable with double underscores (`__`) is automatically mapped to nested config:

```bash
# AUTH__ENABLED becomes auth.enabled
AUTH__ENABLED=true
```

Note: System environment variables starting with underscores are ignored.

### Method 2: Mounted Config File (Medium Priority)

You can mount an external configuration file to override the defaults:

#### Command Line
```bash
CONFIG_FILE=config/local.yaml make debug
```

#### Docker Run
```bash
# Mount a custom config file
docker run -v /path/to/your/config.yaml:/custom/config.yaml \
           -e CONFIG_FILE=/custom/config.yaml \
           ghcr.io/policyengine/policyengine-household-api:current
```

#### Docker Compose
```yaml
version: '3.13'
services:
  household-api:
    image: ghcr.io/policyengine/policyengine-household-api:current
    volumes:
      - ./my-config.yaml:/app/config/custom.yaml
    environment:
      - CONFIG_FILE=/app/config/custom.yaml
      # Still provide secrets via env vars
      - DATABASE__PASSWORD=${DB_PASSWORD}
```

Or, alternately, use the `docker/docker-compose.yml` file and create a `.env` file in your root directory
to set all environment variables. Example:

```
% cat .env
CONFIG_FILE=/code/config/custom.yaml
DATABASE__PASSWORD=your-secret-password
```

#### Kubernetes ConfigMap
```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: household-api-config
data:
  config.yaml: |
    auth:
      enabled: true
---
apiVersion: apps/v1
kind: Deployment
spec:
  template:
    spec:
      containers:
      - name: api
        image: ghcr.io/policyengine/policyengine-household-api:current
        env:
        - name: CONFIG_FILE
          value: /config/config.yaml
        - name: AUTH__ENABLED
          valueFrom:
            secretKeyRef:
              name: auth-value
              key: password
        volumeMounts:
        - name: config
          mountPath: /config
      volumes:
      - name: config
        configMap:
          name: household-api-config
```

### Method 3: Default Config (Lowest Priority)

The default configuration is baked into the Docker image at `/app/config/default.yaml`. This provides sensible defaults for local development and serves as a fallback.

## Configuration Structure

```yaml
app:
  name: Application name (default: policyengine-household-api)
  environment: Environment (can be any string)
  debug: Debug mode (true/false) - When true, if analytics enabled, uses local SQLite database instead of Cloud SQL

rate_limit:
  enabled: Whether configured request limits are enforced (default: true)

# User analytics (opt-in feature)
analytics:
  enabled: Whether to collect user analytics (default: false)
  collect_variable_usage: Whether to collect privacy-safe calculate variable usage metadata when analytics are enabled (default: true)
  cloud_tasks:
    project: Google Cloud project for the analytics task queue
    location: Google Cloud region for the analytics task queue
    queue: Cloud Tasks queue name
    target_url: Internal Cloud Run analytics writer endpoint URL
    service_account_email: Dispatcher service account for Google OIDC tokens
    oidc_audience: Cloud Run writer service audience
    dispatch_deadline_seconds: Cloud Tasks dispatch deadline for writer calls
  database:
    connection_name: Google Cloud SQL connection name
    username: Database username
    password: Database password

auth:
  enabled: Whether authentication via auth0 is required (true/false)
  auth0:
    address: Auth0 domain (without https:// or trailing slash)
    audience: Auth0 audience/API identifier
    test_token: JWT token used only for pre-deployment GitHub Actions tests
    test_token_scopes: Space-delimited OAuth scopes for the static test token

```

## Rate limiting configuration

Request rate limiting is enabled by default. It can be disabled in a mounted
configuration file for local development or end-to-end tests:

```yaml
rate_limit:
  enabled: false
```

The equivalent environment variable is:

```bash
RATE_LIMIT__ENABLED=false
```

The setting must resolve to a Boolean. Invalid types cause application startup
to fail with a configuration error.

These limits count requests by client IP address and apply when the household
app is served directly, for example from the published Docker image. Modal and
Cloud Run workers replay requests into the app with every caller appearing as
`127.0.0.1`, so in the PolicyEngine deployment the public Cloud Run gateway
applies the same limits per caller before forwarding requests, and marks the
requests it counted so the app skips its own limits for them; see
`projects/cloud-run-failover-api/README.md`.

This setting disables every configured request limit, including those on
`/<country_id>/calculate`, `/analytics/calculate/requests`, and the public
`/<country_id>/calculate_demo` endpoint. Do not disable it on a publicly
accessible deployment.

## User Analytics Configuration

User analytics is an **opt-in** feature that collects API usage metrics for monitoring and analysis. By default, analytics is **disabled**.
When analytics is enabled, calculate requests enqueue value-free analytics
events to Cloud Tasks. Cloud Tasks authenticates to the private Cloud Run
writer with a Google OIDC token; it does not mint Auth0 access tokens.

### Enabling Analytics

Analytics can be enabled in three ways:

1. **Via Configuration File** (Recommended for permanent enablement):
```yaml
# In your config file
analytics:
  enabled: true
  collect_variable_usage: true
  cloud_tasks:
    project: your-project
    location: us-central1
    queue: analytics-writes
    target_url: https://writer.run.app/internal/analytics/calculate/write
    service_account_email: tasks-dispatcher@your-project.iam.gserviceaccount.com
    oidc_audience: https://writer.run.app
  database:
    connection_name: your-project:region:instance
    username: analytics_user
    password: ${ANALYTICS_PASSWORD}  # Use env var for password
```

2. **Via Environment Variable**:
```bash
# Enable analytics
ANALYTICS__ENABLED=true

# Optional: disable calculate variable usage metadata while keeping
# request-count analytics enabled
ANALYTICS__COLLECT_VARIABLE_USAGE=false

# Cloud Tasks configuration for calculate analytics writes
ANALYTICS__CLOUD_TASKS__PROJECT=your-project
ANALYTICS__CLOUD_TASKS__LOCATION=us-central1
ANALYTICS__CLOUD_TASKS__QUEUE=analytics-writes
ANALYTICS__CLOUD_TASKS__TARGET_URL=https://writer.run.app/internal/analytics/calculate/write
ANALYTICS__CLOUD_TASKS__SERVICE_ACCOUNT_EMAIL=tasks-dispatcher@your-project.iam.gserviceaccount.com
ANALYTICS__CLOUD_TASKS__OIDC_AUDIENCE=https://writer.run.app

# Provide database credentials
USER_ANALYTICS_DB_CONNECTION_NAME=your-connection
USER_ANALYTICS_DB_USERNAME=your-username
USER_ANALYTICS_DB_PASSWORD=your-password
```

### What Data is Collected

When analytics is enabled, the following metadata is collected per API request:
- Client ID (from JWT token)
- API version
- Endpoint accessed
- HTTP method
- Request content length
- Timestamp

For authenticated `/calculate` requests, the API also records privacy-safe
variable usage metadata:
- Variable names
- The entity type where each variable appeared
- Whether the variable was an input, requested output, or axis variable
- Aggregate counts of entities, periods, and occurrences
- Country/model/API version and response status
- Whether the variable was supported, deprecated allowlisted, or unsupported

Analytics database schema changes are managed with Alembic:
```bash
ANALYTICS_DATABASE_URL=sqlite:////tmp/policyengine-household-api-analytics.db \
  uv run alembic -c projects/analytics-api/alembic.ini upgrade head
uv run alembic current
uv run alembic history
uv run alembic -c projects/analytics-api/alembic.ini revision --autogenerate -m "Describe schema change"
```

Staging and production deploys run `uv run alembic -c projects/analytics-api/alembic.ini upgrade head` before
deploying Modal and Cloud Run services. Because deployed staging and production
run with `ANALYTICS__ENABLED=true`, both environments must configure
`USER_ANALYTICS_DB_CONNECTION_NAME`, `USER_ANALYTICS_DB_USERNAME`, and
`USER_ANALYTICS_DB_PASSWORD`, along with the Cloud Tasks settings above; the
deploy workflow fails before deployment if required analytics configuration is
missing. At runtime, `analytics.enabled=false` skips analytics entirely. When
`analytics.enabled=true`, `/calculate` requests build a value-free analytics
event and enqueue it to Cloud Tasks on a best-effort basis. Analytics context
or enqueue failures are logged as warnings and do not change the `/calculate`
response. The private Cloud Run analytics writer initializes and validates the
analytics database, persists events, and returns `500` on persistence failures
so Cloud Tasks retries the write. The authenticated analytics read endpoint
lazily initializes analytics storage and returns `503` if storage is
unavailable. When adding a new migration, update the runtime Alembic head guard
in `policyengine_household_api/data/analytics_setup.py` in the same PR.

Existing analytics databases that already have the `visits` table but no
`alembic_version` table must be stamped exactly once before running new
migrations. Do this manually before the first deploy that includes Alembic;
otherwise the deploy workflow's `uv run alembic -c projects/analytics-api/alembic.ini upgrade head` step will fail
when Alembic tries to create the existing `visits` table:
```bash
uv run alembic stamp 20260508_0001
uv run alembic -c projects/analytics-api/alembic.ini upgrade head
```

Run the stamp/upgrade sequence first for staging, verify staging, then repeat
it for production. For local development, either set `ANALYTICS_DATABASE_URL`
to a SQLite URL as shown above, or run with `FLASK_DEBUG=1` so Alembic resolves
the local SQLite analytics database path.

### Privacy Considerations

- Analytics is **disabled by default**
- No request/response bodies are logged
- Household values, entity IDs, member relationships, axis bounds, and exact period keys are not logged
- Only metadata about API usage and calculate variable usage is collected
- Data is stored in a separate analytics database

## Auth0 Authentication Configuration

Auth0 authentication is an **opt-in** feature that secures API endpoints with JWT token validation. By default, authentication is **disabled** to simplify local development and testing.

### Enabling Auth0

Auth0 can be enabled in three ways:

1. **Via Configuration File** (Recommended for permanent enablement):
```yaml
# In your config file
auth:
  enabled: true
  auth0:
    address: your-tenant.auth0.com
    audience: https://your-api-identifier
```

2. **Via Environment Variable**:
```bash
# Enable authentication
AUTH__ENABLED=true

# Provide Auth0 configuration
AUTH0_ADDRESS_NO_DOMAIN=your-tenant.auth0.com
AUTH0_AUDIENCE_NO_DOMAIN=https://your-api-identifier
```

### Protected Endpoints

When Auth0 is enabled, the following endpoints require valid JWT tokens:
- `/<country_id>/calculate` - Main calculation endpoint
- `/analytics/calculate/requests` - Calculate analytics endpoint; additionally requires the `read:calculate-analytics` scope

The following endpoints remain unprotected:
- `/` - Home endpoint
- `/liveness_check` - Health check endpoint
- `/readiness_check` - Readiness check endpoint
- `/<country_id>/calculate_demo` - Rate-limited demo endpoint (protected by rate limiting instead)

### Security Considerations

- Authentication is **disabled by default** for local development
- When enabled, all protected endpoints validate JWT tokens against Auth0's JWKS
- The Auth0 domain and audience must match the configured values

## Analytics reset (debug only)

`RESET_ANALYTICS=1` (or `analytics.reset: true` in YAML) wipes the
local SQLite analytics DB on startup. This is **only** consulted when
`FLASK_DEBUG=1`; production never resets the analytics DB.

## Usage Examples

### Production Deployment (Current)

Currently in production, all configuration comes from environment variables:

```bash
# Via GitHub Actions secrets

# Auth0 configuration (opt-in)
AUTH__ENABLED=true  # Enable Auth0 authentication
AUTH0_ADDRESS_NO_DOMAIN=${{ secrets.AUTH0_ADDRESS_NO_DOMAIN }}
AUTH0_AUDIENCE_NO_DOMAIN=${{ secrets.AUTH0_AUDIENCE_NO_DOMAIN }}
AUTH0_TEST_TOKEN_NO_DOMAIN=${{ secrets.AUTH0_TEST_TOKEN_NO_DOMAIN }} # Used for local testing purposes
AUTH0_TEST_TOKEN_SCOPES=read:calculate-analytics # Used for scoped local testing

# Analytics configuration (opt-in)
ANALYTICS__ENABLED=true  # Enable user analytics
USER_ANALYTICS_DB_USERNAME=${{ secrets.USER_ANALYTICS_DB_USERNAME }}
USER_ANALYTICS_DB_PASSWORD=${{ secrets.USER_ANALYTICS_DB_PASSWORD }}
USER_ANALYTICS_DB_CONNECTION_NAME=${{ secrets.USER_ANALYTICS_DB_CONNECTION_NAME }}

```

### Local Development

Use environment variables to override specific settings:

```bash
# AUTH__ENABLED and ANALYTICS__ENABLED are disabled for local dev
docker run -e FLASK_DEBUG=1 \
           -p 8080:8080 \
           -e AUTH__ENABLED=false \
           -e ANALYTICS__ENABLED=false \
           -e DATABASE__PROVIDER=sqlite \
           ghcr.io/policyengine/policyengine-household-api:current
```

#### Template Variable Substitution

The configuration loader supports template variable substitution using `${VAR}` or `$VAR` syntax in YAML files. This allows you to keep sensitive values in a separate file and reference them in your config without setting them as environment variables.

##### How It Works

1. Create a config values file (e.g., `config_values.env`) with your sensitive values:
```bash
# config_values.env
AUTH0_DOMAIN=your-domain.auth0.com
AUTH0_AUDIENCE=https://your-api.example.com
AUTH0_TOKEN=your-test-token
ANALYTICS_PASSWORD=secure-password
```

2. Reference these in your config file using `${VAR}` or `$VAR` syntax:
```yaml
# config/local.yaml
auth:
  enabled: true
  auth0:
    address: ${AUTH0_DOMAIN}
    audience: ${AUTH0_AUDIENCE}
    test_token: ${AUTH0_TOKEN}
    test_token_scopes: ${AUTH0_TOKEN_SCOPES}

analytics:
  enabled: true
  database:
    password: ${ANALYTICS_PASSWORD}
```

3. Use the `CONFIG_VALUE_SETTINGS` environment variable to point to your values file:
```bash
CONFIG_VALUE_SETTINGS=config_values.env CONFIG_FILE=config/local.yaml make debug
```

##### Docker Usage

In Docker, you can mount both the config file and the values file:

```bash
docker run -v /path/to/config.yaml:/app/config/custom.yaml \
           -v /path/to/values.env:/app/config/values.env \
           -e CONFIG_FILE=/app/config/custom.yaml \
           -e CONFIG_VALUE_SETTINGS=/app/config/values.env \
           ghcr.io/policyengine/policyengine-household-api:current
```

Or with Docker Compose:
```yaml
version: '3.13'
services:
  household-api:
    image: ghcr.io/policyengine/policyengine-household-api:current
    volumes:
      - ./my-config.yaml:/app/config/custom.yaml
      - ./my-values.env:/app/config/values.env
    environment:
      - CONFIG_FILE=/app/config/custom.yaml
      - CONFIG_VALUE_SETTINGS=/app/config/values.env
```

##### Kubernetes Usage

With Kubernetes, you can use ConfigMaps or Secrets:

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: household-api-values
stringData:
  values.env: |
    AUTH0_DOMAIN=your-domain.auth0.com
    AUTH0_AUDIENCE=https://your-api.example.com
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: household-api-config
data:
  config.yaml: |
    auth:
      enabled: true
      auth0:
        address: ${AUTH0_DOMAIN}
        audience: ${AUTH0_AUDIENCE}
---
apiVersion: apps/v1
kind: Deployment
spec:
  template:
    spec:
      containers:
      - name: api
        env:
        - name: CONFIG_FILE
          value: /config/config.yaml
        - name: CONFIG_VALUE_SETTINGS
          value: /secrets/values.env
        volumeMounts:
        - name: config
          mountPath: /config
        - name: values
          mountPath: /secrets
      volumes:
      - name: config
        configMap:
          name: household-api-config
      - name: values
        secret:
          secretName: household-api-values
```

##### Important Notes

- **Flask Auto-loading**: Flask automatically loads `.env` files when `python-dotenv` is installed and the `FLASK_DEBUG` environment variable is set to true. This will cause these values to override any external config files you specify, which may be undesirable for a given use case. To prevent this, either:
  - Name your values file something other than `.env` (e.g., `config_values.env`)
  - Set `FLASK_SKIP_DOTENV=1` when running Flask
  
- **Validation**: The loader validates that all referenced variables in the config file exist in the values file, providing clear error messages if any are missing

- **Format**: The values file uses standard `.env` format:
  - `KEY=value` pairs, one per line
  - Comments start with `#`
  - Empty lines are ignored
  - No quotes needed around values (they'll be included literally if present)

## Using ConfigLoader in Code

To use the configuration system in new code:

```python
from policyengine_household_api.utils import get_config_value

# Get nested configuration
auth_enabled = get_config_value("auth.enabled", False)
```

## Best Practices

1. **Never put secrets in config files** - Use environment variables for sensitive data
2. **Use mounted configs for structure** - Define your infrastructure layout in config files
3. **Use env vars for secrets** - Override sensitive values at runtime
4. **Version control your configs** - Keep config files in source control (without secrets)
5. **Environment-specific configs** - Have separate config files for dev/staging/prod
