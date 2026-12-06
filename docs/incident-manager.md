# Incident Manager

The **incident-manager** service is IncidentLens' **system of record** for incidents. An alert
comes and goes; an incident is the *record* that something went wrong:
- when it started,
- who acknowledged it,
- when it was resolved,
- everything that happened in between.

The service stores incidents in PostgreSQL ([docs/database.md](database.md)) and offers an API to
open, list, update and annotate them.

**Coming later:**
- **Milestone 4.3:** Alertmanager opens and resolves incidents automatically, with deduplication,
  severity classification and MTTD/MTTR.
- **Milestone 4.4:** runbooks and postmortems built on these records.

## Concepts in plain English

| Term | Meaning |
|---|---|
| **Incident** | An unplanned problem that hurts (or may hurt) users, tracked from start to finish. |
| **Severity** | How bad it is: `sev1` (worst) to `sev4`. Decides how urgently people respond. |
| **Status** | Where the incident is in its lifecycle: `open` → `acknowledged` → `resolved` → `closed`. |
| **Timeline** | The list of events (created, status changed, severity changed, notes). It is never edited, only added to, so the history is trustworthy for postmortems. |
| **ORM (SQLAlchemy)** | Lets Python code work with table rows as objects instead of writing SQL by hand. |
| **Migration (Alembic)** | A versioned script that creates or changes tables. Each runs exactly once per database. |

## Severity levels

| Severity | Meaning | Example |
|---|---|---|
| `sev1` | Critical: a core function is down for most users | Payments fail for everyone |
| `sev2` | Major: badly degraded, or down for some users | 20 % of orders fail |
| `sev3` | Minor: partial or slow, a workaround exists | Inventory P95 latency 2 s |
| `sev4` | Low: no real user impact yet | One pod restarting, others healthy |

## Status lifecycle

```
open ──► acknowledged ──► resolved ──► closed
  │                          ▲   │
  └──────────────────────────┘   └──► open   (reopen: the problem came back)
```

| Change | When | Sets |
|---|---|---|
| open → acknowledged | Someone is working on it | `acknowledged_at` |
| open / acknowledged → resolved | Users are no longer affected | `resolved_at` |
| resolved → closed | Follow-up done (postmortem, tickets). **Final** | `closed_at` |
| resolved → open | The problem came back | clears `resolved_at` |

Any other change returns **409 Conflict** with the allowed next statuses, and nothing is saved.
These timestamps are what MTTD (time to detect) and MTTR (time to recover) will be computed from in 4.3.

## API

Base address: `http://localhost:8004` (locally, or through port-forward). Interactive docs: `/docs`.

| Method and path | What it does | Success | Errors |
|---|---|---|---|
| `POST /incidents` | Open an incident | 201 + incident with timeline | 422 invalid input |
| `GET /incidents` | List, newest first. Filters: `status`, `service`, `severity`; paging: `limit` (1–200, default 50), `offset` | 200 `{items, total, limit, offset}` | 422 |
| `GET /incidents/{id}` | One incident with its timeline | 200 | 404, 422 (not a UUID) |
| `PATCH /incidents/{id}` | Change `status` and/or `severity` | 200 | 404, 409 not allowed, 422 |
| `POST /incidents/{id}/notes` | Add a note to the timeline (allowed even when closed) | 201 + the event | 404, 422 |
| `GET /health` | Liveness: the process is up (does **not** check the database) | 200 | |
| `GET /ready` | Readiness: runs `SELECT 1` on the database | 200 | 503 database unreachable |
| `GET /metrics` | Prometheus metrics | 200 | |

Every write accepts an optional `actor` (who did it; default `"api"`), recorded in the timeline.
If the database is down, API calls answer **503** (try again later) rather than a generic 500.

### Try it (PowerShell)

Forward the port in one terminal:

```powershell
kubectl --context kind-incidentlens -n incidentlens port-forward svc/incident-manager 8004:8004
```

In a second terminal:

```powershell
$base = "http://localhost:8004"

# Open an incident. -ContentType tells the API the body is JSON.
$inc = Invoke-RestMethod -Method Post "$base/incidents" -ContentType "application/json" `
    -Body '{"title":"Payments slow","service":"payments","severity":"sev3","actor":"siddhi"}'
$inc.id

# Acknowledge it, add a note, resolve it:
Invoke-RestMethod -Method Patch "$base/incidents/$($inc.id)" -ContentType "application/json" -Body '{"status":"acknowledged","actor":"siddhi"}'
Invoke-RestMethod -Method Post  "$base/incidents/$($inc.id)/notes" -ContentType "application/json" -Body '{"message":"CPU limit too low, raised to 250m","actor":"siddhi"}'
Invoke-RestMethod -Method Patch "$base/incidents/$($inc.id)" -ContentType "application/json" -Body '{"status":"resolved","actor":"siddhi"}'

# The timeline:
(Invoke-RestMethod "$base/incidents/$($inc.id)").events | Format-Table id, at, kind, message, actor

# All open incidents for payments:
(Invoke-RestMethod "$base/incidents?status=open&service=payments").items
```

Expected timeline:

```
id kind           message                                      actor
-- ----           -------                                      -----
 1 created        Incident opened with severity sev3           siddhi
 2 status_changed Status changed from open to acknowledged     siddhi
 3 note           CPU limit too low, raised to 250m            siddhi
 4 status_changed Status changed from acknowledged to resolved siddhi
```

An invalid change, e.g. closing an incident that isn't resolved, makes `Invoke-RestMethod` throw an
error whose message is the 409 detail: `Cannot change status from 'open' to 'closed'. Allowed: acknowledged, resolved`.

## Data model

```
incidents                                  incident_events (the timeline)
┌──────────────────────────────┐           ┌──────────────────────────────┐
│ id            UUID  PK       │ 1       * │ id           integer PK (1,2,3…)│
│ title, service, summary      │◄──────────│ incident_id  UUID FK (cascade) │
│ severity  sev1..sev4  CHECK  │           │ at           timestamptz      │
│ status    open..closed CHECK │           │ kind  created|status_changed| │
│ started_at   (problem began) │           │       severity_changed|note   │
│ created_at   (recorded)      │           │ message, actor               │
│ acknowledged_at, resolved_at │           └──────────────────────────────┘
│ closed_at, updated_at        │
└──────────────────────────────┘
```

Design decisions:
- **Times are `timestamptz` in UTC.** The API always returns times with a zone (`...Z`), and `started_at` must include one (`2026-12-06T10:00:00Z`). This avoids "which time zone was that?" mistakes during incidents.
- **`started_at` and `created_at` are separate:** the problem may start before anyone records it. The gap between them is the detection time (MTTD, in 4.3).
- **Status and severity are text with a `CHECK` constraint**, not a Postgres `ENUM`: the database rejects bad values even if a program bypasses the API, and adding a value later is a simple migration.
- **UUID ids:** they can't be guessed or counted, and can be created without asking the database.
- **API models (`app/models.py`) are separate from tables (`app/db_models.py`)**, so the API can stay stable when the tables change.

## Code layout

```
services/incident-manager/
├── app/
│   ├── main.py          FastAPI app; /health, /ready (checks the DB), /metrics; DB errors → 503
│   ├── config.py        Settings, including DATABASE_* (password required, kept secret)
│   ├── db.py            Engine (connection pool) and one session per request
│   ├── db_models.py     The tables (SQLAlchemy)
│   ├── models.py        API request/response shapes (Pydantic)
│   ├── incidents.py     Business rules: create, lifecycle, timeline (reused by 4.3's webhook)
│   ├── routes.py        HTTP endpoints → incidents.py
│   ├── migrate.py       `python -m app.migrate`: wait for the DB, then apply migrations
│   └── metrics.py, middleware.py, logging_config.py, tracing.py   (same as the other services)
├── migrations/          Alembic: env.py + versions/0001_create_incidents.py
├── alembic.ini
└── tests/               pytest against a real PostgreSQL (testcontainers)
```

## Migrations

The tables are created and changed only by **Alembic** migration scripts in `migrations/versions/`.
The database remembers which ones it has (table `alembic_version`), so each runs once.

In Kubernetes, an **init container** runs `python -m app.migrate` before the app starts, on every pod start:
1. It waits until Postgres accepts connections (up to about 1 minute).
2. It runs `alembic upgrade head`. When the schema is already current, that does nothing.

See its log:

```powershell
kubectl --context kind-incidentlens -n incidentlens logs deploy/incident-manager -c migrations
# INFO [app.migrate] Connecting to postgres.incidentlens.svc:5432/incidents as incident_manager
# INFO [alembic.runtime.migration] Running upgrade  -> 0001, Create the incidents and incident_events tables.
# INFO [app.migrate] Database schema is up to date
```

To change the schema later (Milestone 4.3 does this):

1. Change `app/db_models.py`.
2. Add a migration (from `services/incident-manager`, with a local database running):
   `alembic revision -m "add fingerprint"`. Then write `upgrade()` and `downgrade()` in the new file.
3. Run the tests. `test_migrations_create_exactly_the_tables_the_code_expects` fails if the migrations and `db_models.py` don't match.

Rules for safe migrations: only add (columns, tables, indexes) in one release, and remove in a
later one. A pod running the old code must still work while the new pod starts.

## Run it on your PC

You need a local PostgreSQL. The quickest is a throwaway container (data is lost when it's removed):

```powershell
# 1. Start Postgres 19 with the same database and user names as in the cluster:
docker run -d --name incidents-db -p 5432:5432 -e POSTGRES_USER=incident_manager `
    -e POSTGRES_PASSWORD=local-dev-only -e POSTGRES_DB=incidents postgres:19.0-trixie

# 2. Settings: copy the example and set DATABASE_PASSWORD=local-dev-only in .env
cd services\incident-manager
Copy-Item .env.example .env
notepad .env

# 3. Install, create the tables, start the service:
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
python -m app.migrate
uvicorn app.main:app --port 8004 --reload
```

Open `http://localhost:8004/docs`. Stop: `Ctrl+C`, then `docker rm -f incidents-db`.

## Tests

```powershell
cd services\incident-manager
.\.venv\Scripts\python.exe -m pytest -v
```

The tests use a **real PostgreSQL**: [testcontainers](https://testcontainers.com/) starts a
throwaway `postgres:19.0-trixie` container for the run and removes it afterwards, on your PC and
in GitHub Actions. **Docker Desktop must be running.**
- The first run downloads the image.
- After that, the 88 tests take about 20 s.

They cover:
- every endpoint, filter and paging
- all valid and invalid status changes (409)
- 404 and 422 errors
- the timeline
- `/ready` and the API with the database down (503)
- the migrations matching the code, and the database's own CHECK constraints
- metrics and traces, including SQL spans

Why not SQLite? It differs from Postgres in types, time zones and constraints, so tests could pass
on SQLite and fail in production.

## Observability

Nothing extra was needed, because the service uses the same building blocks as the other three:
- **Metrics:** the Service Overview dashboard, the SLO rules and the alerts (ServiceDown, error rate, latency...) include `incident-manager` automatically. Business metrics:
  - `incidents_created_total{severity}`
  - `incident_status_changes_total{status}`
- **Logs:** JSON lines in Loki, `{namespace="incidentlens", app="incident-manager"}`. Incident log lines carry `incident_id`.
- **Traces:** each request in Tempo contains one span per SQL query (`SELECT incidents`, `INSERT incidents`...), with the SQL text. This shows exactly where a slow request spent its time.

The traffic generator doesn't call incident-manager. Its SLO alerts stay quiet until it gets
real traffic (they need more than 0.05 requests per second).

## Security

- The database password comes from the Secret `postgres-credentials` (`secretEnv` in `deploy/helm/values/incident-manager.yaml`). It never appears in Git, the Deployment or logs.
- Least privilege: the `incident_manager` role owns only the `incidents` database; it is not a superuser.
- Only incident-manager pods can reach Postgres (NetworkPolicy).
- Input validation on every field: lengths, allowed values, a time zone on times, no future start times.
- **No authentication yet:** the API is reachable only inside the cluster (ClusterIP). 4.3 adds a token for the Alertmanager webhook.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Pod stuck in `Init:0/1` or `Init:Error` | The migration step can't reach the database. Check its log: `kubectl logs deploy/incident-manager -c migrations`. Then check `postgres-0` is Running ([database.md](database.md#troubleshooting)). |
| `CreateContainerConfigError` | The Secret `postgres-credentials` is missing. |
| Pod Running but `0/1` Ready | `/ready` fails: the database is down or the password is wrong. Look at the app log: `kubectl logs deploy/incident-manager`. |
| `password authentication failed` | The Secret changed after Postgres' first start: [database.md](database.md#change-a-password). |
| API answers 503 `Database unavailable` | Postgres is down or restarting. The service reconnects by itself when it's back. |
| Local: `ValidationError ... database_password` at start | Set `DATABASE_PASSWORD` in `.env` (copy `.env.example`). |
| Tests fail with `Error while fetching server API version` / Docker errors | Docker Desktop isn't running. Start it, then rerun pytest. |
| No SQL spans in traces | SQLAlchemy must stay on 2.0.x: `opentelemetry-instrumentation-sqlalchemy` 0.66b3 silently does nothing on 2.1 (see `requirements.txt`). |
