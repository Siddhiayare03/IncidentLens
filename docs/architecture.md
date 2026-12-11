# IncidentLens Architecture

## Phase 1: Application Services

IncidentLens monitors three sample microservices. Each one is a small FastAPI application that can be built, tested and deployed on its own.

```
             ┌──────────────────┐  ┌──────────────────┐  ┌──────────────────┐
  client ──► │  Orders  :8001   │  │ Payments  :8002  │  │ Inventory :8003  │
             │  /health         │  │  /health         │  │  /health         │
             │  /orders         │  │  /payments       │  │  /inventory      │
             └──────────────────┘  └──────────────────┘  └──────────────────┘
                 in-memory             in-memory             in-memory
```

In Phase 1 the services **do not call each other**. Each one stands alone, which keeps it simple to run and test. Calls between services can be added later, when they're useful for showing how a failure in one service spreads to another. (Still true at the end of Phase 5, on purpose: adding them would change every SLO baseline, chaos result and load-test number measured so far. Listed as a future improvement in [demo.md](demo.md#known-limitations-and-future-improvements).)

## Layers inside each service

Every service uses the same small set of layers:

| Layer | File | Responsibility |
|---|---|---|
| Entry point | `app/main.py` | Creates the FastAPI app, sets up logging, defines `/health` |
| Configuration | `app/config.py` | Reads settings from environment variables and checks them when the service starts |
| API | `app/routes.py` | HTTP endpoints. Turns requests into store calls, and returns 404 when something isn't found |
| Validation | `app/models.py` | Pydantic models. Invalid input is rejected with HTTP 422 before any code runs |
| Data | `app/storage.py` | A store class kept in memory. Routes get it through FastAPI's dependency injection (`Depends(get_store)`) |

### Why dependency injection for storage

The routes don't create the store themselves: FastAPI hands it to them. This gives two benefits:

1. **Tests** swap in a fresh store for every test (see `tests/conftest.py`), so tests never share data.
2. **Phase 4** can replace the in-memory store with a PostgreSQL-backed store without rewriting the routes.

### Why each service is separate

Each service has its own `requirements.txt`, tests, Dockerfile and `.env.example`, and there is no shared code library. This repeats a few lines (health check, config), but it means:
- one service's dependencies can change without affecting the others
- each service gets its own image, version and deployment
- Kubernetes (Phase 2) and CI (Phase 3) can treat each service as a separate unit

## Container images

| Choice | Reason |
|---|---|
| `python:3.12-slim` base | Small official image; fewer packages means fewer security issues |
| Dependencies installed before the code is copied | Docker reuses the cached dependency layer when only code changes, so rebuilds are faster |
| Runs as `appuser` (UID 10001), not root | Least privilege: a compromised process has limited power |
| `.dockerignore` excludes tests and `.env` | Smaller image, and secrets are never copied in |
| `PYTHONUNBUFFERED=1` | Logs appear immediately in `docker logs`, which Loki will collect in Phase 2 |

## Health endpoints

| Endpoint | Question it answers | Kubernetes probe | What happens on failure |
|---|---|---|---|
| `GET /health` | "Is the process working?" | Liveness | The container is **restarted** |
| `GET /ready` | "Can it accept requests right now?" | Readiness | The pod gets **no traffic** until it recovers, but it is not restarted |

Both always succeed today. In Phase 4, `/ready` will also check the database, so a database outage stops traffic instead of causing pointless restarts.

## Kubernetes deployment (Phase 2)

```
   your PC                         kind cluster "incidentlens" (a Docker container)
 ┌──────────┐  port-forward   ┌──────────────── namespace: incidentlens ─────────────────┐
 │ browser/ │ ──────────────► │  Service orders:8001  ──►  Pod (Deployment orders)       │
 │ terminal │                 │  Service payments:8002 ──► Pod (Deployment payments)     │
 └──────────┘                 │  Service inventory:8003 ─► Pod (Deployment inventory)    │
                              └──────────────────────────────────────────────────────────┘
```

- Each service has a **Deployment** (keeps 1 pod running and replaces it if it dies) and a **ClusterIP Service** (a stable internal address).
- Pods have CPU and memory **requests and limits**, and run as non-root with a read-only filesystem and no Linux capabilities.
- **Helm:** one shared chart (`deploy/helm/incidentlens-service`) is installed three times, as separate releases named `orders`, `payments` and `inventory`. Each release has its own small values file in `deploy/helm/values/`. Shared settings (probes, limits, security) live in one place, but each service can still be upgraded or rolled back on its own.
- Files: `deploy/kind/kind-config.yaml` and `deploy/helm/`. See [kubernetes.md](kubernetes.md) and [helm.md](helm.md) for the step-by-step guides.
- Since Phase 3 the releases are rendered and applied by **Argo CD** instead of `helm upgrade` (see below).

## Observability (Phase 2)

```
 services (/metrics) ◄── scrape every 30s ── Prometheus ──► Grafana dashboards
                                                │
                                                └── alert rules ──► Alertmanager
```

- Each service exposes **request metrics** (`http_requests_total`, `http_request_duration_seconds`) and **one business metric**, defined in `app/metrics.py` and recorded by `app/middleware.py`. The `route` label is the route *pattern* (to avoid high cardinality), and probe/scrape endpoints are excluded so they don't hide real traffic.
- A **ServiceMonitor** (from our Helm chart) tells Prometheus to scrape each service.
- The monitoring stack is **kube-prometheus-stack** (Prometheus Operator, Prometheus, Grafana, Alertmanager, kube-state-metrics, node-exporter) in the `monitoring` namespace, configured by `deploy/monitoring/kube-prometheus-stack-values.yaml`.
- The Grafana admin password is a random value in a Kubernetes Secret, never stored in Git.
- Dashboards are stored as JSON in Git and shipped by the `incidentlens-monitoring` chart. The same chart ships the alert rules (`rules/incidentlens-alerts.yaml`, loaded as a `PrometheusRule`, unit-tested with promtool). Alertmanager groups IncidentLens alerts by alert and service and routes them to an `incidentlens` receiver, which posts them to Discord (Milestone 3.4; the webhook URL lives only in a Kubernetes Secret) and will also call the incident webhook in Phase 4. Only alerts named `IncidentLens…` are sent; built-in Kubernetes alerts are not. See [alerts.md](alerts.md) and [notifications.md](notifications.md).
- See [observability.md](observability.md).

## Logging (Phase 2)

```
 services (JSON to stdout) ──► Alloy (reads via Kubernetes API) ──► Loki ──► Grafana (Explore, dashboard Logs row)
 Kubernetes events ───────────►┘
```

- Services log **one JSON object per line** (`app/logging_config.py`), with one access-log line per request from `app/middleware.py`. Probe and `/metrics` requests are not logged. Locally, `LOG_FORMAT=text` keeps logs readable.
- **Alloy** (one pod) collects logs from every pod in every namespace, plus **Kubernetes events**, through the Kubernetes API (no host access). Its permissions are reduced to pods, pod logs, namespaces and events.
- **Loki** runs as a single pod, keeps logs for 2 days on the pod's disk, and is a Grafana data source.
- Loki labels are kept few (`namespace`, `app`, `pod`, `container`); fields such as `level` and `status` are parsed at query time with `| json`.
- See [logging.md](logging.md).

## Tracing (Phase 2)

```
 services (OpenTelemetry, OTLP/HTTP :4318) ──► Alloy (batch) ──► Tempo ──► Grafana (Explore, dashboard Traces row)
```

- `app/tracing.py` creates one **server span** per request (automatic FastAPI instrumentation; probes and `/metrics` skipped). `app/routes.py` adds one **custom span** per service: `orders.create`, `payments.process`, `inventory.update_stock`.
- Tracing is off by default (`TRACING_ENABLED=false`) and switched on by the Helm chart, so local runs and tests never try to send anything.
- Services send to **Alloy**, not directly to Tempo (collector pattern): the storage can change without touching application code.
- **Tempo** runs as a single pod and keeps traces for 2 days on the pod's disk.
- **Logs ↔ traces:** JSON log lines written during a request carry `trace_id` / `span_id`. Grafana turns them into links in both directions.
- See [tracing.md](tracing.md).

## SLOs and error budgets (Phase 4)

- Per service, request-based SLOs over a rolling 7 days: availability 99.5 % (no 5xx) and latency 99 % (within 0.5 s). Recording rules pre-calculate the SLIs, burn rates and error budget remaining; multiwindow burn-rate alerts (14.4× over 1 h, 6× over 6 h) reach Discord like the other alerts. See [slo.md](slo.md).
- A synthetic traffic generator (`deploy/traffic/`) keeps about 1 request/s flowing, so the SLIs always have data on the local cluster.
- Prometheus keeps 8 days on a 5 GiB persistent volume, enough for the 7-day window.
- Known blind spot: the SLIs are measured by the services themselves, so a service that is completely down records nothing; `ServiceDown` / `NoAvailablePods` cover that.

## Incident Manager and PostgreSQL (Phase 4)

```
 namespace incidentlens
 ┌──────────────────────────────────────────────────────────────────────────────┐
 │ incident-manager :8004 ─┐ SQL :5432   postgres-0 (StatefulSet, 1 GiB PVC)      │
 │  /ready = SELECT 1      ├───────────►  db incidents (owner incident_manager)   │
 │ orders :8001 ───────────┘             db orders    (owner orders)            │
 │  /ready: no DB check                  exporter sidecar :9187 ──► Prometheus   │
 │  (both: migrations init container)    ▲ NetworkPolicy: only these clients     │
 │ payments / inventory / traffic ───────✗                                       │
 └──────────────────────────────────────────────────────────────────────────────┘
```

- **incident-manager** is the system of record for incidents: an API to open, list, update and annotate them, with a status lifecycle (open → acknowledged → resolved → closed, reopen allowed) enforced in `app/incidents.py` and an append-only timeline. See [incident-manager.md](incident-manager.md).
- It is the first service with a database: **PostgreSQL 19** as a StatefulSet with its own volume, deployed by Argo CD from `deploy/postgres/`. The app logs in with its own least-privilege role; passwords live only in a hand-made Secret. See [database.md](database.md).
- **Schema changes** are Alembic migrations, run by an init container (`python -m app.migrate`) before each pod starts. A test fails if the migrations and the SQLAlchemy models drift apart.
- **Readiness vs liveness:** `/ready` checks the database (no traffic while it's down), `/health` does not (restarting the app wouldn't fix the database).
- Same metrics, logs and traces as the other services, plus one span per SQL query.
- **Alerts become incidents (4.3):** Alertmanager sends every IncidentLens alert to Discord *and* to `POST /webhooks/alertmanager` (bearer token from a Secret). incident-manager correlates alerts by service into one incident (a partial unique index guarantees one active incident per service, even under concurrent webhooks), reopens incidents that flap within 30 minutes, auto-resolves when all alerts clear, and classifies severity with a fixed rule (alert category × service tier). Each incident keeps its alerts (labels, annotations, times) as the evidence the Phase 5 investigation starts from.
- **Reliability numbers:** `started_at`, `detected_at`, `acknowledged_at`, `resolved_at` give MTTD, MTTA and MTTR (`GET /incidents/stats`, `incident_time_to_resolve_seconds`). A meta-alert (`IncidentLensIncidentWebhookFailing`) reports in Discord when incidents stop being recorded.
- **Orders on PostgreSQL (4.5):** orders stores orders in its own database and role (created by an Argo CD PostSync Job, because the first-start script can't change an existing database), with paged `GET /orders` and 503 on database errors. Its `/ready` deliberately does *not* check the database, so a database outage shows up as 503s that the availability SLO counts, instead of "connection refused" that it can't see. A postgres-exporter sidecar publishes database metrics; `IncidentLensPostgresDown` and `IncidentLensPostgresConnectionsHigh` alert on them. See [database.md](database.md).
- **Runbooks and postmortems (4.4):** every alert's `runbook` annotation links to a step-by-step procedure in [docs/runbooks/](runbooks/README.md) (shown in Discord). After an incident, `GET /incidents/{id}/postmortem` turns its record (times, timeline, alerts) into a Markdown draft with the sections of [docs/postmortems/TEMPLATE.md](postmortems/TEMPLATE.md); a human completes the root cause and action items and commits it to `docs/postmortems/`. Incident lifecycle: alert → incident → runbook → recovery → postmortem.

## Investigator (Phase 5)

```
 POST /investigations ──┐
 auto loop (5.4) ───────┴► investigator :8005  (LangGraph workflow, app/graph.py)
                            triage ─► collect ─► hypothesize ─► verify ─► decide ─┬──────────────► report
                              │          │                                          └► ask_ai ─► check_ai ┘
                              │          │                                  (5.3, LLM_PROVIDER: none | fake | anthropic)
 incident-manager ◄──GET──────┘          ├──GET──► Kubernetes API (Role: get/list, 1 namespace)
   GET /incidents/{id}                   ├──GET──► Prometheus (metrics)
                                         ├──GET──► Loki (error/warning logs)
                                         └──GET──► Tempo (failed/slow traces)

 report ──POST /incidents/{id}/rca (RCA token)──► incident-manager: rca_reports table,
                                                  "rca_attached" timeline event,
                                                  probable cause in the postmortem draft
```

- A separate service, so the reasoning (rules in 5.2, Claude in 5.3) and later the remediation
  (Phase 6, a different service again) stay apart from incident recording. It keeps no state of
  its own: the report is stored by incident-manager, next to the incident it explains.
- **Read-only towards the cluster.** Its only write is the report, with a token of its own that
  can do nothing else. A report is advice: it never changes an incident's status.
- Collectors run concurrently; a failing source becomes an `errors` entry, never a crash, and
  caps the confidence of every cause that needed it.
- `rules-v1` is ten known causes with explainable confidence arithmetic. It stays as the
  baseline the LLM is measured against in Phase 6.
- **AI second opinion (5.3):** after the rules decide, an LLM may analyse the same evidence.
  Its answer is advisory (`llm` + `agreement` in the report); the rules' conclusion is always
  the official one. It has no tools, and plain code (`app/llm/guard.py`) removes every claim
  that cites no evidence, invented evidence or invented numbers, and rejects an answer whose
  cause isn't grounded in abnormal evidence. The default provider is `none`; the kind cluster
  runs an offline `fake`; the paid Claude API (`anthropic`) is not enabled.
- **Automatic investigation (5.4):** a reconcile loop inside the investigator asks
  incident-manager every 30 s for new Alertmanager incidents without an RCA report, investigates
  each once and posts a summary to Discord. Pull, not push: incident-manager doesn't know the
  investigator exists, so recording incidents never depends on it. "Has a stored report" is the
  record of what is done, which survives restarts and prevents duplicates.
- The only pod with a Kubernetes API token; the chart gives every other pod none. See
  [investigator.md](investigator.md).

## Remediation (Phase 6, C4)

```
 RCA report ─► remediator :8006 (pull loop, 15 s) ──propose──► incident-manager: remediations
                                                               + append-only remediation_audit
 person ── remediate.ps1 ──approve / reject (approval token)──►        │
                                                                        ▼ approved
 remediator ──claim──► pre-checks ──► dry run (C4a) │ one PATCH + recovery check (C4b) ──► result
                         │
                         ├──GET/PATCH*──► Kubernetes API (Deployments orders/payments/inventory, pods)
                         │                 * PATCH: Role + admission policy, restart annotation only
                         └──sync*──► Argo CD API, account `remediator` (sync only, same three apps)
```

- A **third** separate service. The investigator stays read-only, incident-manager stays the
  record, and the only code that could ever change a workload is small and does nothing else.
- **Proposals are automatic, decisions are human.** The approval token exists only in
  incident-manager and on the person's PC; the remediator's own token can propose and report,
  never approve.
- **Pull, not push.** The remediator has no endpoint that starts an action. It takes approved work from
  incident-manager, claims it atomically, and checks again *at that moment* that the action is still safe.
- **Allowlist, not commands.** Two actions on three targets, mapped to fixed API requests. RBAC
  pins every rule to those objects by name, and each write has a second guard: an admission
  policy (restart annotation only) and an Argo CD account limited to get + sync on three apps, disabled by default. `REMEDIATION_MODE` is
  `dry-run`: real execution was proven in two approved live tests (C4b-2) and switched off again.
  See [remediation.md](remediation.md).

## CI/CD and GitOps (Phase 3)

```
 pull request ─► GitHub Actions: tests, Helm, alert rules, Alertmanager config ─► build + Trivy scan (no push)
 merge to main ─► same checks ─► push images ghcr.io/siddhiayare03/incidentlens-<svc>:sha-<commit>
                              └─► Deploy job: commit tag sha-<commit> into deploy/helm/values/
                                                         │
 kind cluster: Argo CD ◄── polls GitHub (~2–3 min) ◄──────┘
                 └─► renders deploy/helm/incidentlens-service + values ─► rolling update
```

- **CI** (`.github/workflows/ci.yaml`) checks every pull request and push. Images are only built from code that passed, and only pushed from `main` (`sha-<commit>`) and release tags (`1.2.3`); never `latest`. See [ci-cd.md](ci-cd.md).
- **GitOps:** Argo CD (namespace `argocd`) deploys the services, PostgreSQL, the traffic generator and the `incidentlens-monitoring` chart from Git. An app-of-apps (`deploy/argocd/root-app.yaml`) creates one Application per file in `deploy/argocd/apps/`; an AppProject limits them to this repository, the `incidentlens`/`monitoring` namespaces and namespaced resources. Self-heal undoes manual drift; rollback = `git revert`. See [gitops.md](gitops.md).
- The monitoring tools (Prometheus stack, Loki, Alloy, Tempo) and Argo CD itself remain Helm installs.
- **Notifications:** Alertmanager posts IncidentLens alerts to a Discord channel through a webhook ([notifications.md](notifications.md)).
- Every deployment is a Git commit with a timestamp: the "recent deployments" evidence used in Phases 4–5.

## Network policies (C5-3)

Every pod in `incidentlens` refuses incoming connections from other pods unless a rule allows
it (ingress default-deny). The allowed connections, deployed by Argo CD from `deploy/network/`:

```
 traffic-generator, loadtest-locust ──► orders :8001, payments :8002, inventory :8003
 investigator, remediator ───────────► incident-manager :8004
 Alertmanager (monitoring) ──────────► incident-manager :8004   (alert webhook)
 Prometheus (monitoring) ────────────► every service's /metrics
 incident-manager, orders ───────────► postgres :5432           (deploy/postgres/)
 anything else ──────────────────────✗
```

Health probes, the API server's service proxy and `kubectl port-forward` are not affected;
outgoing traffic is not restricted. See [network.md](network.md).

All security measures in one place, with the known gaps: [security.md](security.md).

## Data design notes

- **IDs** for orders, payments and incidents are random UUIDs, created by the service.
- **Money** (`Payments.amount`) uses `Decimal`, not `float`, so values like `0.10` stay exact. It appears as a string in JSON (`"499.99"`), at most 2 decimal places.
- **Timestamps** are stored in UTC.
- **Inventory** starts with three sample items. `PUT /inventory/{item_id}` creates an item or replaces it.
