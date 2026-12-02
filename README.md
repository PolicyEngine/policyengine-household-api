# PolicyEngine Household API 

A version of the PolicyEngine API that runs the `calculate` endpoint over household object. To debug locally, run `make debug`. 

## Quick self-hosted run

If you want to try the API without requesting hosted credentials, run a published Docker image:

```
docker run --rm -p 8080:8080 ghcr.io/policyengine/policyengine-household-api:current
```

Image tags mirror the hosted API's release channels:

| Tag | Meaning |
| --- | --- |
| `current` (also `latest`) | Same model version as the hosted API's default channel |
| `frontier` | Next week's model version, same as the hosted `frontier` channel |
| `us-<version>` | Exact policyengine-us version, e.g. `us-1.726.0` |

`current` and `frontier` move weekly — `docker pull` to refresh. A container
serves exactly one model version; the hosted API's request-body `version`
routing does not exist locally, so run one container per version to compare.

The image can take a little time to initialize on first start and is best run on a machine with roughly
4 GB of RAM available.

Then inspect the service metadata:

```
curl http://localhost:8080/
```

and send calculations to:

```
http://localhost:8080/us/calculate
```

To run a policyengine-us version that has no published tag, build and run it
yourself:

```
docker build -f gcp/policyengine_household_api/Dockerfile.production \
  --build-arg POLICYENGINE_US_VERSION=1.725.0 -t household-api:us-1.725.0 .
docker run --rm -p 8080:8080 household-api:us-1.725.0
```

Hosted API docs live at https://www.policyengine.org/us/api.

## Local development with Docker Compose

To run this app locally via Docker Compose:

```
% make docker-build
% make docker-run
```

and point your browser at http://localhost:8080 to access the API.

To develop the code locally, you will want to instead start only the Redis docker container and a one-off
API container, with your local filesystem mounted into the running docker container.

```
% make services-start
% make docker-console
```

Then inside the container, start the Flask service:

```
policyapi@[your-docker-id]:/code$ make debug
```

and point your browser at http://localhost:8080 to access the API.

### Running with other PolicyEngine services

If you're running this alongside other PolicyEngine services (e.g., the main API) and need
containers to communicate across projects, use the external network mode:

```
% make docker-network-create   # Create shared network (once)
% make docker-run-external     # Run with external network
```

This connects the household API to a shared `policyengine-api_default` network that other
PolicyEngine docker-compose projects can also join.

For development with external networking:

```
% make docker-network-create
% make services-start-external
% make docker-console
```

## Period-key conventions

Inputs and outputs on `/calculate` use calendar period keys:

- **Year key** — `"2026"`. Treated as the value for the entire year.
- **Month key** — `"2026-01"`. Treated as the value for that single month.

Prefer `YYYY` or `YYYY-MM`. Single-calendar-period aliases such as
`year:2026`, `month:2026-01`, and `2026-1` also work. If multiple aliases set
the same period, the last non-null value supplies the input.
Day-defined variables also accept `YYYY-MM-DD`, and eternity-defined
variables also accept `ETERNITY`.

Each PolicyEngine variable has a fixed `definition_period`.
In the US model, `employment_income`, `state_name`, and `rent` are
year-defined. Variables like `snap_earned_income` and `snap_gross_income`
are month-defined.

### Recommended pattern: stay consistent within a request

Pick one cadence per request and use it everywhere:

| You want         | Send inputs as     | Request outputs as     |
| ---------------- | ------------------ | ---------------------- |
| Annual totals    | `{"2026": V}`      | `{"2026": null}`       |
| A specific month | `{"2026-01": V}`   | `{"2026-01": null}`    |

If you only think in yearly amounts, use year keys for everything — including
monthly variables. For numeric monthly variables, numbers and quoted numeric
inputs such as `"1200"` supply the annual total. Budget calculations use
the decimal value of quoted literals. Numeric expressions use the engine's
evaluator before conversion to the variable's storage type. The API
distributes the total as `V/12` across the 12 months before the engine runs.
Boolean, string, and enum variables broadcast the annual value across months.
For an annual output, the engine sums monthly flows and selects December's
value for monthly stocks.

If you need per-month variation, key both the input and the output to the
same month.

### Sending both annual and monthly inputs for the same variable

You can pin specific months while letting the year value cover the rest.
For numeric MONTH-defined variables, the year value is treated as the
**annual total**: explicit monthly values consume part of the budget, and
the remainder splits evenly across the unset months, following the
allocation rule in OpenFisca's `set_input_divide_by_period`.

```jsonc
// Annual $1200 with June pinned to $600. Remaining $600 splits across
// the other 11 months as raw float ≈ $54.55/mo.
"snap_earned_income": {"2026": 1200, "2026-06": 600}
```

For boolean / string / enum MONTH-defined variables, explicit monthly values
override the year-broadcast for that month while the year value applies to
the rest:

```jsonc
// "SUA all year except LUA in June".
"snap_utility_allowance_type": {"2026": "SUA", "2026-06": "LUA"}
```

For the annual budget check, the API returns a 400 when **every month** is
explicit and the monthly values don't sum to the annual total. The check uses
the decimal representations of the numbers so that values such as `0.1` and
`0.2` add up to `0.3`. On numeric variables, the budget includes monthly
strings and booleans that the engine can coerce to numbers. With 0 to 11
explicit months, the API distributes the remainder across the unset months as
floating-point values, even when it is negative. With an annual budget, the
API returns a 400 if an explicit month or generated share is outside the
variable's finite numeric range. An output-request `null` does not count as
an input. In `{"2026": 1200, "2026-06": null}`, the year supplies June's
value and the result includes that value at `"2026-06"`.

### What goes wrong when you mix shapes

When a request supplies only some months for a monthly variable and requests
an annual output on any monthly variable for that year, the missing months
use the engine's fallback, which may be 0 or a formula-derived value. The API
returns a `warnings` array for that combination if there is no annual input
covering the missing months.

### What the API echoes back

Output keys are echoed back exactly as you sent them. Accepted input keys
and values are echoed unchanged. Period aliases and annual inputs are
normalized only in the engine's copy. Deprecated variables may be omitted
with a warning.

## Development rules

1. Every endpoint should return a JSON object with at least a "status" and "message" field.

Please note that we do not support branched operations at this time.
