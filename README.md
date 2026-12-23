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

- **Year key** — `"2026"` (or `"year:2026"`). Treated as the value for the
  entire year.
- **Month key** — `"2026-01"` (or `"month:2026-01"`). Treated as the value for
  that single month.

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
monthly variables. For an amount that accrues over the year, such as income,
the API treats the year value as the annual total and distributes it as `V/12`
across the 12 months before the engine runs; the engine returns the annual sum
on the way back. For a level, such as `current_pregnancy_month` or an asset
balance, the year value is copied to every month, and reading the year returns
the last month's value. Booleans, strings, and enums are copied too.

If you need per-month variation, key both the input and the output to the
same month.

### Sending both annual and monthly inputs for the same variable

You can pin specific months while letting the year value cover the rest.
For monthly amounts, the year value is treated as the **annual total**:
explicit monthly values consume part of the budget, and the remainder splits
evenly across the unset months.

```jsonc
// Annual $1200 with June pinned to $600. Remaining $600 splits across
// the other 11 months as raw float ≈ $54.55/mo.
"snap_earned_income": {"2026": 1200, "2026-06": 600}
```

For monthly levels, booleans, strings and enums, explicit monthly values
override the year-broadcast for that month while the year value applies to
the rest:

```jsonc
// "SUA all year except LUA in June".
"snap_utility_allowance_type": {"2026": "SUA", "2026-06": "LUA"}
```

The API rejects these with a 400 only when **every month** of the year is
explicit AND those months are more than 6 cents from the annual total, which
allows for rounding each month to the cent. The months are then used as sent.
Partial monthly overrides (any number from 0 to 11 explicit months) are
accepted; the remainder is distributed across the unset months even when it's
negative. Output-request `null` slots don't count as inputs, so
`{"2026": 1200, "2026-06": null}` keeps both: the year expands as usual and
the engine returns June's value.

### Which keys each variable takes

| Variable defined per | Input keys |
| -------------------- | ---------- |
| Year     | One calendar year: `"2026"` |
| Month    | One calendar month, `"2026-01"`, or one calendar year, split as above |
| Day      | One day: `"2026-01-15"` |
| Eternity | `"ETERNITY"`, or a single calendar year. One key per variable. |

A month key on a yearly variable doesn't set the calendar year: use the year
key. Give each period one value, under one spelling.

A monthly variable can also be requested for a fiscal year, such as
`"year:2025-10"`, or for several years. An amount returns the sum of its
months, and a level returns its last month's value.

### Numbers

Send a number, or text that writes one plain decimal number, such as
`"1200"` or `"-1.5e3"`. The two mean the same. Expressions such as `"100*12"`
are refused.

A result that isn't a finite number is written as `"Infinity"`,
`"-Infinity"` or `"NaN"`. `null` means that the value couldn't be calculated;
`warnings` says which one.

### Requests a later release will refuse

These still return a 200, with a message in `warnings` that names the field.
A later release will return a 400 instead:

- An input period outside the table above, or an output of a yearly variable
  for a day, for several years or for a year that doesn't start in January.
- Different values for one period under two spellings.
- `true` or `false` for a number, a fraction for a whole-number variable, or
  a number too large for the model.
- In `axes`: axes in one list with different counts or entity types, or more
  than 10,000 points in all.

### What goes wrong when you mix shapes

Sending a single-month input (`{"2026-01": V}`) on a monthly variable but
requesting an annual output (`{"2026": null}`) is the most common pitfall.
The other 11 months default to 0 in the engine, so the annual sum looks like
a year of benefits even though only January was actually specified. The same
goes for a fiscal year with some months unset. The API
returns a `warnings` array in the response when it detects this combination
so you can correct the request before relying on the number.

### What the API echoes back

Output keys are echoed back exactly as you sent them. Input keys are
preserved unchanged; the year-to-month split happens internally and never
shows up in the response.

### Differences from API v1

API v1 (`api.policyengine.org`) passes the household to the model with less
checking, so the same request can behave differently there. The household API:

- keeps one person's monthly values from changing another person's months;
- applies a monthly level to its own month only, where API v1 can carry it
  into later months;
- adds the `warnings` about partial years.

## Development rules

1. Every endpoint should return a JSON object with at least a "status" and "message" field.

Please note that we do not support branched operations at this time.
