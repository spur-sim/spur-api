# spur-api

An HTTP API service wrapping [spur](https://github.com/spur-sim/spur), a mesoscopic railway
simulation engine, so it can be driven by anything that speaks HTTP rather than only
Python. MIT-licensed, like spur itself.

**Status: prototype.** Simulation runs execute in a background worker (arq/Redis), with
Postgres persisting projects, runs, and structured events. Submitting a run returns
immediately with `status=queued`; poll `GET /v1/runs/{id}` until it reaches `completed`,
`failed`, or `cancelled`, then read the events.

**Known limitations**
- **Polling only.** No WebSocket/SSE streaming yet. Deferred until polling latency is a
  real problem; the data already lives in Postgres, so streaming can be added without
  changing the existing endpoints.
- **spur is installed from its `main` branch**, not a released version, so a new spur
  commit can change behaviour under this service. Pin to a release once spur publishes one.
- **Single tenant.** Auth is a static API-key check (below), with no users, orgs, or roles.

## Quickstart (Docker)

```bash
docker compose up --build
```

This starts Postgres, Redis, the API (`localhost:8000`, running migrations on startup), and
a worker. Then, in another terminal:

```bash
# Create a project (a spur "ProjectSpec" - components/routes/tours/trains)
curl -s -X POST http://127.0.0.1:8000/v1/projects \
  -H "Content-Type: application/json" \
  -d @tests/fixtures/line4_project.json | tee /tmp/project.json

PROJECT_ID=$(python3 -c "import json; print(json.load(open('/tmp/project.json'))['id'])")

# Submit a run - returns immediately with status=queued; a worker picks it up
curl -s -X POST "http://127.0.0.1:8000/v1/projects/$PROJECT_ID/runs" \
  -H "Content-Type: application/json" \
  -d '{"until": 3600}' | tee /tmp/run.json

RUN_ID=$(python3 -c "import json; print(json.load(open('/tmp/run.json'))['id'])")

# Poll until it's done
curl -s "http://127.0.0.1:8000/v1/runs/$RUN_ID"

# Fetch structured events (IN/OUT/LOC) from the run
curl -s "http://127.0.0.1:8000/v1/runs/$RUN_ID/events?limit=10"
```

## Quickstart (local, without Docker)

Requires a running Postgres and Redis (see `.env.example` for the expected connection
strings, or run just those two services via `docker compose up postgres redis`).

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
alembic upgrade head
uvicorn spur_api.main:app --reload &
arq spur_api.worker.settings.WorkerSettings &
```

Then follow the same curl walkthrough as above.

## Running tests

Tests need a real Postgres and Redis too (see `tests/conftest.py` for the expected
connection strings - defaults assume dev instances on ports 5433/6380 to avoid colliding
with anything already running on the standard ports). Then:

```bash
pytest
```

## Reproducible runs

Runs use random jitter, so by default two runs of the same project differ. Every run has a
`seed`: pass one when submitting to make the run repeatable, or omit it and the server picks
one and records it on the run.

```bash
# Same project + same seed = identical events
curl -s -X POST "http://127.0.0.1:8000/v1/projects/$PROJECT_ID/runs" \
  -H "Content-Type: application/json" -d '{"until": 36900, "seed": 42}'
```

To replay a run you didn't seed, read its `seed` from `GET /v1/runs/{id}` and resubmit with
it. Compare scenarios by using the same seed on both, so differences come from your change and
not from random draws. Reproducibility holds for a given version of spur.

To see how variable a project is, ask for several runs at once with `seeds`:

```bash
curl -s -X POST localhost:8000/v1/projects/$PROJECT_ID/runs \
  -H "Content-Type: application/json" -d '{"seeds": 20}'
```

That queues 20 runs that differ only in seed, counting up from `seed` (or from one the server
picks), and returns the first. They share a `batch_id`; `GET /v1/runs?batch_id=...` lists them.
A run submitted on its own has no `batch_id`. Each worker process runs one simulation at a
time, so a batch finishes sooner with more workers (`docker-compose.yml` starts four).

## Naming runs

A run can carry a `name`, so that it can be told from others of the same project. Give one
when submitting, or set, change or remove it afterwards:

```bash
curl -s -X POST "http://127.0.0.1:8000/v1/projects/$PROJECT_ID/runs" \
  -H "Content-Type: application/json" -d '{"name": "Baseline, new timetable"}'

curl -s -X PATCH "http://127.0.0.1:8000/v1/runs/$RUN_ID" \
  -H "Content-Type: application/json" -d '{"name": "Baseline"}'
```

Names are optional, need not be unique, and are at most 200 characters. A null or blank name
removes it; a run without one is known by when it was submitted and its seed.

## Validating a project

`POST /v1/validate` checks a project without saving it and reports **every** problem at
once, each with the path to the offending item. It accepts any JSON, so an editor can check a
draft that isn't valid yet:

```bash
curl -s -X POST http://127.0.0.1:8000/v1/validate \
  -H "Content-Type: application/json" -d @draft.json
```

```json
{
  "valid": false,
  "issues": [
    {"severity": "error", "path": "components[2].args.capcity",
     "message": "Unknown argument 'capcity' for TimedTrack. Expected: traversal_time, capacity"},
    {"severity": "warning", "path": "tours[0].routes",
     "message": "Tour has no routes; trains on it will not move"}
  ]
}
```

It always returns `200`: an invalid project is a result, not an error. Errors make a project
invalid; warnings (things that are allowed but probably unintended) don't. The checks are
listed in spur's [JSON specification guide](https://spur-sim.readthedocs.io/en/latest/guide/json_specification.html#checking-a-project).

- **Saving is permissive.** `POST`/`PUT /v1/projects` still accept a project with structural
  errors, so an editor can save work in progress. Validate when you want to know.
- **Running is not.** Submitting a run validates the project first. If it has errors you get
  `422` with `{"detail": ..., "issues": [...]}`, and no run is created or queued. Warnings
  don't block a run.
- Argument *values* (a negative traversal time, say) are only checked when the model is
  built, so those still fail the run itself rather than the submission.

## Run metrics

Once a run has started, its events can be turned into results:

```bash
# Aggregates: run totals, and stats per component and per train
curl -s "http://127.0.0.1:8000/v1/runs/$RUN_ID/summary"

# One row per train per component, with in/out times, scheduled times and delays
curl -s "http://127.0.0.1:8000/v1/runs/$RUN_ID/visits?train_uid=T-0&limit=20"
```

`/summary` reports dwell time (occupancy), headway between trains, arrival and departure
delay, and an on-time percentage (`?on_time_threshold=120`, in simulation time units).
`/visits` takes `train_uid`, `component_uid`, `limit` (max 10000) and `offset`. The numbers
come from spur's `analyze`; see spur's
[analysis guide](https://spur-sim.readthedocs.io/en/latest/guide/analysis.html) for exact
definitions. Trains are held to their schedule, so delays are never negative.

- A run that is still `queued` returns `409`. A run that is running, cancelled or failed
  reports the metrics of the events it has produced so far, with its `status`.
- A finished run's results are kept (at the default threshold) in the `run_results` table, so
  they are only worked out once. Its rows can be deleted at any time and are made again when
  next asked for; delete them all if a new spur changes what the figures mean.
- Delays are measured against the project as it was **when the run was submitted**: each run
  keeps a copy of the project spec, so editing a project afterwards doesn't change the results
  of earlier runs, and a run that was queued before an edit still runs the old version. The
  copy is roughly 80 KB for the Line 4 example. Runs created before this existed fall back to
  the project's current spec.

## Project shape

A "project" is exactly `spur.io.schema.ProjectSpec` (components/routes/tours/trains) plus
API-owned metadata (`id`, `owner`, timestamps) - see `spur_api/schemas/project.py`. This is
deliberately not a divergent resource model: anything valid for `spur.io.formats.read_project_json`
is valid here.

A project may also carry spur's optional `extensions` section: data a tool keeps with the
project that the simulation has no use for, such as an editor's layout, keyed by a namespace
of the tool's choosing. The API stores and returns it exactly as given and never looks inside;
the only check is that it is a JSON object.

## Authentication

Off by default. To require an API key on every endpoint except `/healthz` and `/readyz`:

```bash
SPUR_API_AUTH_ENABLED=true
SPUR_API_API_KEYS='["some-long-random-key"]'
```

Clients then send `Authorization: Bearer some-long-random-key`. A project's `owner` is
recorded as a short hash of the key that created it, never the key itself.

## Building a front end

- **Browser access (CORS).** A web app served from a different origin than the API needs
  the API to allow it. Set the origins, as a JSON list, and leave it empty (the default)
  to disable CORS entirely:

  ```bash
  SPUR_API_CORS_ORIGINS='["http://localhost:3000"]'
  ```

  Only list origins you control; `["*"]` is for local experiments. Alternatively, serve the
  app and the API from one origin behind a reverse proxy and you don't need this at all.
  Clients authenticate with the bearer header, not cookies.
- **What can go in a project?** `GET /v1/catalog` lists every component, jitter and collection
  type, with each parameter's `name`, `type` (`integer`, `number`, `string` or `boolean`),
  `required`, `default` and `description`. It is built from spur itself, so it always matches
  what a project can use. Pair it with `POST /v1/validate` to check what the user has built.
- **Listing projects** (`GET /v1/projects`) returns lightweight summaries (id, name,
  timestamps, and counts of components/routes/tours/trains), newest first, with
  `limit`/`offset`. Fetch `GET /v1/projects/{id}` for the full spec.
- **Scenarios.** `POST /v1/projects?base_project_id={id}` stores a project as a scenario of
  another: an option to be compared with it. A scenario made from a scenario belongs to the same
  base, so a family is one base and its scenarios. `GET /v1/projects?base_project_id={id}` lists
  a base's scenarios, and every project carries its `base_project_id`. Deleting a base leaves its
  scenarios as projects of their own.
- **Saving without overwriting.** A project has a `version`: 1 when created, one more each
  time it is replaced. Send the version you loaded as `If-Match` on `PUT /v1/projects/{id}`.
  If someone else has saved since, the API answers 412 with the current `version` and changes
  nothing, so two browser tabs can't silently overwrite each other. Without `If-Match` a save
  always goes ahead. Each run records the `project_version` it was submitted at. A project
  also has an `inputs_version`: the version at which its components, routes, tours or trains
  last changed. A run is out of date when its `project_version` is lower than that; saves that
  change only the name or `extensions` (a tidied layout, say) don't make runs out of date.
- **Progress.** A run reports `sim_time_now` and `until_target`, so progress is
  `sim_time_now / until_target`. `until_target` is set as soon as the run is submitted:
  the `until` you asked for, or otherwise the latest tour end time in the project.
- The interactive API reference is served at `/docs`, and the OpenAPI spec at
  `/openapi.json`, which most front-end toolchains can generate a typed client from.

## Configuration

See `.env.example`.
