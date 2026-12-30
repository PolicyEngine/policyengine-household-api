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

Every input and output on `/calculate` is keyed by a period string. Two shapes
are supported:

- **Year key** — `"2026"`. Treated as the value for the entire year.
- **Month key** — `"2026-01"`. Treated as the value for that single month.

Each PolicyEngine variable has a fixed `definition_period` (year or month).
Annual variables like `employment_income` and `state_name` are defined for
the year; monthly variables like `snap_earned_income`, `snap_gross_income`,
and `rent` are defined for the month.

### Recommended pattern: stay consistent within a request

Pick one cadence per request and use it everywhere:

| You want         | Send inputs as     | Request outputs as     |
| ---------------- | ------------------ | ---------------------- |
| Annual totals    | `{"2026": V}`      | `{"2026": null}`       |
| A specific month | `{"2026-01": V}`   | `{"2026-01": null}`    |

If you only think in yearly amounts, use year keys for everything — including
monthly variables. For numeric inputs, the API treats the year value as the
annual total and distributes it as `V/12` across the 12 months before the
engine runs; the engine returns the annual sum on the way back. Booleans,
strings, and enums are broadcast unchanged across months.

If you need per-month variation, key both the input and the output to the
same month.

### Sending both annual and monthly inputs for the same variable

You can pin specific months while letting the year value cover the rest.
For numeric MONTH-defined variables, the year value is treated as the
**annual total**: explicit monthly values consume part of the budget, and
the remainder splits evenly across the unset months. This matches the
hosted v1 API and OpenFisca's `set_input_divide_by_period`.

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

The API only rejects with a 400 when **every month** of the year is
explicit AND those monthlies don't sum to the annual total — that's an
"Inconsistent input" the engine can't reconcile. Partial monthly
overrides (any number from 0 to 11 explicit months) are accepted; the
remainder is distributed across the unset months even when it's negative
(matching v1 / OpenFisca exactly). Output-request `null` slots don't
count as inputs, so `{"2026": 1200, "2026-06": null}` keeps both: the
year expands as usual and the engine returns June's value.

### What goes wrong when you mix shapes

Sending a single-month input (`{"2026-01": V}`) on a monthly variable but
requesting an annual output (`{"2026": null}`) is the most common pitfall.
The other 11 months default to 0 in the engine, so the annual sum looks like
a year of benefits even though only January was actually specified. The API
returns a `warnings` array in the response when it detects this combination
so you can correct the request before relying on the number.

### What the API echoes back

Output keys are echoed back exactly as you sent them. Input keys are
preserved unchanged; the year-to-month split happens internally and never
shows up in the response.

## Old variable names

A new model version can rename a variable, move it to another entity or drop
it. The API then answers a request that holds the old name with a warning
instead of an error:

- A name with a clear successor is read as the new one. A result asked for
  with `null` is returned under the new name and under the old one.
- A name without one is ignored.
- If the request has an entry under both names for the same period, the new
  one wins.

Two names moved from the SPM unit to each person:

- `has_co_denver_dhs_elderly_disabled` is now
  `is_co_denver_dhs_elderly_disabled`. A yes for a unit of several people is
  ignored, because it doesn't say which person it means.
- `ca_ala_general_assistance_personal_property_eligible` kept its name. On the
  unit, the result is a yes only if it is a yes for every person. A result for
  a year is the answer for December, as in the older model.

The list is in `policyengine_household_common/deprecated_inputs.py`. An entry
applies only where the running model no longer has the old name in its old
place.

## Cash aid for a pregnancy alone

In ten states, cash aid for a pregnancy alone depends on the month of the
pregnancy. There `is_pregnant` is not enough, and the API returns a warning
that names the missing entry. Most of these states read
`current_pregnancy_month`. Send it with a key for each month, such as
`2026-05`.

## Development rules

1. Every endpoint should return a JSON object with at least a "status" and "message" field.

Please note that we do not support branched operations at this time.
