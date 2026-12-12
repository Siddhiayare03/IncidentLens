# IncidentLens: Progress Summary

Snapshot taken **2026-12-06**, after Milestone 4.3 was merged and deployed.
Use it to pick the project up again, in a new session or after a break. The detailed guides
are in `docs/`; this file says where things stand and why.

---

## 1. Project architecture

IncidentLens is a cloud-native SRE / AIOps learning platform. It watches sample microservices,
detects failures, records incidents, and will later investigate them (AI, Phase 5) and fix them
safely with human approval (Phase 6). Everything currently runs **locally**: Docker Desktop and
a kind cluster. No AWS resources exist.

```
 Developer PC (Windows 11, PowerShell, VS Code, Python 3.12, Docker Desktop with data on D:)
 │
 │ git push / pull request
 ▼
 GitHub: Siddhiayare03/IncidentLens (public)
 ├─ GitHub Actions CI: tests ─ Helm lint ─ promtool ─ amtool ─► Docker build + Trivy ─► push GHCR ─► Deploy job
 │                                                                                    (bot commits image tag)
 └─ GHCR: ghcr.io/siddhiayare03/incidentlens-{orders,payments,inventory,incident-manager}  (public packages)
 │
 │ Argo CD polls Git every 2-3 min
 ▼
 kind cluster "incidentlens" (1 node, Kubernetes v1.37.0, kube context: kind-incidentlens)
 ├─ namespace incidentlens
 │   ├─ orders :8001        ┐
 │   ├─ payments :8002      ├─ FastAPI, in-memory data, /health /ready /metrics, JSON logs, OTel traces
 │   ├─ inventory :8003     ┘
 │   ├─ incident-manager :8004 ── SQL ──► postgres-0 (StatefulSet, Postgres 19, 1 Gi PVC)
 │   │    incident API + Alertmanager webhook          ▲ NetworkPolicy: only incident-manager may connect
 │   └─ traffic-generator (curl loop, about 1 request/s to the 3 sample services)
 ├─ namespace monitoring
 │   ├─ kube-prometheus-stack: Prometheus (8d retention, 5 Gi PVC), Grafana, Alertmanager,
 │   │                         kube-state-metrics, node-exporter, Prometheus Operator
 │   ├─ Loki (logs, 48h)   ├─ Alloy (collects pod logs → Loki, OTLP traces → Tempo)   └─ Tempo (traces, 48h)
 └─ namespace argocd: Argo CD v3.6.4 (app-of-apps: incidentlens-root → 7 Applications)

 Alert flow:
 Prometheus rules ─► Alertmanager ─┬─► Discord channel (webhook URL from Secret)
                                   └─► incident-manager POST /webhooks/alertmanager (bearer token)
                                          → dedup, correlate by service, classify sev1-4,
                                            auto-resolve, reopen, MTTD/MTTA/MTTR
```

### Services

| Service | Port | Purpose | Storage |
|---|---|---|---|
| orders | 8001 | Create and list orders | In memory (moves to PostgreSQL in 4.5) |
| payments | 8002 | Record payments (Decimal amounts) | In memory |
| inventory | 8003 | Stock levels (3 sample items) | In memory |
| incident-manager | 8004 | System of record for incidents; turns alerts into incidents | PostgreSQL `incidents` database |

All services have `/health` (liveness), `/ready` (readiness; incident-manager's checks the
database), `/metrics` (Prometheus), JSON logs carrying `trace_id`, and OpenTelemetry traces.
They run as non-root (uid 10001) with a read-only root filesystem and all capabilities dropped.

### incident-manager in brief

- **API:** `POST/GET /incidents`, `GET /incidents/stats?days=7`, `GET/PATCH /incidents/{id}`, `POST /incidents/{id}/notes`, `POST /webhooks/alertmanager`.
- **Lifecycle:** open → acknowledged → resolved → closed. A resolved incident can be reopened; closed is final. An invalid change returns 409.
- **Severity:** sev1–sev4 = alert category (outage / degraded / risk) × service tier (orders and payments are tier 1). Automatic changes only ever raise severity.
- **Tables:** `incidents`, `incident_events` (append-only timeline), `incident_alerts`. Alembic migrations `0001` and `0002`, run by an init container (`python -m app.migrate`).
- **Stack:** SQLAlchemy 2.0.59 (pinned; see section 9), psycopg 3, Alembic. Tests use testcontainers with a real Postgres.

---

## 2. Milestones

### Completed

| Phase / milestone | What it delivered | PR |
|---|---|---|
| **Phase 1: Local application foundation** | 3 FastAPI services, health endpoints, Dockerfiles, pytest, README | before PRs |
| **Phase 2: Kubernetes and observability** | kind, shared Helm chart, probes, Prometheus, Grafana dashboard, Loki + Alloy, OpenTelemetry → Tempo, alert rules with promtool tests | before PRs |
| **3.1 CI** | GitHub Actions: tests, Helm lint, alert-rule tests, Docker builds | #1 |
| **3.2 Images** | GHCR publishing, `sha-<7>` and version tags, Trivy scan (report only), SBOM; v0.5.0 released | #3, #4 |
| **3.3 GitOps** | Argo CD app-of-apps, the CI Deploy job commits image tags, rollback = `git revert` | #5, #6, #7 |
| **3.4 Notifications** | Alertmanager → Discord, Go message template, amtool CI check | #8 |
| **4.1 SLOs** | Availability 99.5 % and latency 99 % < 0.5 s over 7 days, error budgets, multiwindow burn-rate alerts, SLO dashboard, traffic generator | #9 |
| **4.2 Database + incident-manager** | PostgreSQL StatefulSet, incident API, lifecycle, timeline, Alembic, chart features `secretEnv` and `migrations` | #10 |
| **4.3 Alerts → incidents** | Webhook, dedup, correlation, severity classification, auto-resolve, reopen, MTTD/MTTA/MTTR, migration 0002, init-container ImagePullFailure fix, webhook meta-alert | #11 |

### Pending

| Milestone | Scope (approved Phase 4 plan; each milestone still needs its own plan and approval) |
|---|---|
| **4.4 Runbooks + postmortems** ← **NEXT** | Runbook per failure type, blameless postmortem template, postmortem draft generated from incident data (no AI) |
| 4.5 Orders on PostgreSQL | Needed for the database-connection-exhaustion chaos scenario; Postgres metrics (postgres_exporter); NetworkPolicy update |
| 4.6 Chaos + load | 6 scenarios: OOM, bad image, CPU throttling, DB connection exhaustion, latency injection, bad config. Fault injection off by default (latency / 5xx switches), Locust load tests, exact fault start times feeding MTTD |
| Phase 5: AI investigation | LangGraph workflow, evidence tools (Prometheus, Loki, Tempo, Kubernetes events, deploy history), hypotheses, verification, structured RCA with confidence. Read-only |
| Phase 6: Evaluation + remediation | Ground-truth labels, rule-based baseline, accuracy, false positives, latency, token cost; approval workflow, allowlisted executor, audit log, recovery verification |
| Optional final phase | Terraform + AWS (EC2, k3s). In the tech stack, not in the phase plan. Needs a cost estimate and explicit approval |
| Deferred to the end (the user asked) | Hands-on failure-scenario practice and interview questions |
| Optional, not done | Discord webhook URL rotation test (needs a new webhook from the user) |
| Housekeeping, later | Old `.git` folder in the home directory; check costs in the old AWS account (EKS context `three-tier-eks`) |

Rough overall progress: **about 55 %** by effort.

---

## 3. Files created and modified (by area)

```
.github/workflows/ci.yaml                     CI: tests (4 services), Helm, promtool, amtool (config + routing test),
                                               Docker + Trivy + GHCR push, Deploy job (bot commits tags)
deploy/kind/kind-config.yaml                  1-node kind cluster "incidentlens"
deploy/argocd/
  argocd-values.yaml                          Argo CD Helm values (insecure server, 120s+60s reconciliation, no dex/notifications)
  project.yaml                                AppProject: this repo, namespaces incidentlens/monitoring/argocd, no cluster-scoped resources
  root-app.yaml                               App-of-apps (automated prune, NO selfHeal)
  pause-sync.yaml / sync-now.yaml             Pause / resume patches (see section 9)
  apps/ orders, payments, inventory, incident-manager, incidentlens-monitoring, postgres, traffic
deploy/helm/incidentlens-service/             Shared chart (v0.5.0): Deployment, Service, ServiceMonitor; secretEnv; migrations init container
deploy/helm/values/{orders,payments,inventory,incident-manager}.yaml   Per-service values (CI updates `tag:`)
deploy/helm/incidentlens-monitoring/          Chart: dashboards (service-overview, slo-overview), rules/*.yaml → PrometheusRules, promtool tests
deploy/monitoring/
  kube-prometheus-stack-values.yaml           Prometheus, Grafana, Alertmanager (Discord + incident webhook)
  loki-values.yaml, alloy-values.yaml, tempo-values.yaml
  alertmanager-tests/{firing,resolved}.json   Sample data for previewing the Discord message
deploy/postgres/                              statefulset, service, init-configmap (app role), networkpolicy
deploy/traffic/traffic-generator.yaml         Synthetic traffic
services/{orders,payments,inventory}/         app/ (main, config, routes, models, storage, metrics, middleware, logging_config, tracing), tests/, Dockerfile
services/incident-manager/                    app/ (+ db, db_models, incidents, alert_ingest, classification, webhook, migrate),
                                               migrations/ (0001, 0002), alembic.ini, tests/ (147 tests)
scripts/generate-traffic.ps1                  Ad-hoc test traffic through port-forwards
docs/                                         architecture, kubernetes, helm, observability, alerts, notifications, logging,
                                               tracing, ci-cd, gitops, slo, incident-manager, database
README.md, CLAUDE.md, .gitignore
INCIDENTLENS_PROGRESS.md                      This file
```

---

## 4. Git state

| Item | Value |
|---|---|
| Branch | `main` (working tree clean apart from this file) |
| Latest commit | `ecf127d Deploy sha-60157fe [orders, payments, inventory, incident-manager]` (CI bot) |
| Latest merge | `60157fe Merge pull request #11 from Siddhiayare03/phase-4.3-alert-webhook` |
| Merged PRs | #1, #3–#11 (#2 was a deliberately failing CI demo, closed without merging) |
| Workflow | Feature branch → push → PR → the user merges with `gh pr merge N --merge --delete-branch` → the CI bot commits `Deploy sha-<7>` → **`git pull`** after every merge |
| Commit identity | `Siddhiayare03` with the GitHub noreply email. Commits end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`; PR bodies end with the Claude Code line |
| Line endings | `core.autocrlf=true`; CRLF warnings are normal |

---

## 5. Cluster and deployment status

**kind cluster `incidentlens`:** 1 node, `Ready`, Kubernetes v1.37.0. Always use
`--context kind-incidentlens`. The kubeconfig also holds an old EKS context, `three-tier-eks`.

**Argo CD applications:** all `Synced` and `Healthy` on `ecf127d`. Automatic sync is active
(`selfHeal: true` on the children; the root has no selfHeal).

| Application | Source | Running |
|---|---|---|
| incidentlens-root | `deploy/argocd/apps/` | creates the 7 below |
| orders / payments / inventory | shared chart + values | `sha-60157fe` |
| incident-manager | shared chart + values | `sha-60157fe`, DB at migration `0002` |
| postgres | `deploy/postgres/` | `postgres:19.0-trixie`, PVC `data-postgres-0` 1 Gi |
| traffic | `deploy/traffic/` | `curlimages/curl:8.23.0` |
| incidentlens-monitoring | `deploy/helm/incidentlens-monitoring` | 2 dashboards, PrometheusRules `-alerts` and `-slo` |

**Manual Helm installs (not Argo):**

| Release | Namespace | Chart |
|---|---|---|
| monitoring | monitoring | kube-prometheus-stack 94.4.1 (revision 8) |
| loki | monitoring | loki 21.6.5 (app 3.7.11) |
| alloy | monitoring | alloy 1.16.0 (app v1.22.0) |
| tempo | monitoring | tempo 3.2.1 (app 3.1.1) |
| argocd | argocd | argo-cd 10.20.4 (app v3.6.4) |

**Hand-made Secrets** (never in Git; how to create each is in the docs):

| Secret | Namespace | Keys | Guide |
|---|---|---|---|
| grafana-admin | monitoring | admin-user, admin-password | observability.md |
| alertmanager-discord | monitoring | webhook-url | notifications.md (`New-DiscordSecret`) |
| incident-manager-webhook | monitoring **and** incidentlens (same value) | token | incident-manager.md (`New-WebhookToken`) |
| postgres-credentials | incidentlens | postgres-password, app-password | database.md (`New-PostgresSecret`) |

**Current data:** 2 incidents:
- 1 manual (the 4.2 verification incident, resolved)
- 1 opened by Alertmanager (the 4.3 test, resolved, 3 alerts)

No IncidentLens alerts are firing, and Alertmanager has 0 failed sends.

---

## 6. Monitoring configuration

### Prometheus
- Picks up every ServiceMonitor, PodMonitor and PrometheusRule in the cluster (`*SelectorNilUsesHelmValues: false`).
- **Retention 8d / 4 GB, on a 5 Gi PVC (local-path).** The SLOs need 7 days.
- Each service's ServiceMonitor scrapes `/metrics` every 30 s.
- Metrics: `http_requests_total{method,route,status}`, `http_request_duration_seconds`, business counters. incident-manager adds `incidents_created_total`, `incident_status_changes_total`, `incident_time_to_resolve_seconds`, `incidents_active`, `incident_webhook_alerts_total`.
- **14 alert rules:**
  - Symptoms: ServiceDown (per service), NoAvailablePods, HighErrorRate, HighLatency
  - Kubernetes causes: ImagePullFailure (containers **and init containers**), ContainerRestarting, OOMKilled, MemoryNearLimit, CPUThrottling
  - Pipeline: IncidentWebhookFailing
  - SLO burn rates: Availability / Latency × Fast / Slow
  - Every rule has a `service` label (rebuilt with `label_replace`) and a runbook annotation.
- **22 SLO recording rules:** SLI ratios over 5m to 7d, burn rates, budget remaining.
- **Burn-rate alerts:**
  - fast: 14.4× over 1h and 5m, `for` 2m, critical
  - slow: 6× over 6h and 30m, `for` 15m, warning
  - guard: more than 0.05 requests/s

### Grafana
- Admin login from the Secret `grafana-admin`. Dashboards are loaded from labelled ConfigMaps into the "IncidentLens" folder.
- Dashboards:
  - `incidentlens-overview` (25 panels)
  - `incidentlens-slo` (20 panels, including the "Incidents" row)
- Data sources: Prometheus, Loki (trace_id → Tempo link), Tempo (trace → logs, node graph).

### Loki / Alloy / Tempo
- **Loki:** monolithic, filesystem storage, retention 48h, no persistence, no gateway or cache.
- **Alloy:** discovers pods → `loki.source.kubernetes` → Loki. OTLP receiver on 4317 and 4318 → batch → Tempo. Services send traces to `http://alloy.monitoring.svc:4318`.
- **Tempo:** OTLP gRPC and HTTP, retention 48h, no persistence.

### Alertmanager (v0.35.1)
- **Routing:**
  - default receiver `null`; `Watchdog` → `null`
  - `alertname =~ "IncidentLens.+"` → `incidentlens` (Discord), grouped by alertname and service, group_wait 30s, group_interval 5m, repeat 4h, **`continue: true`**
  - the same alerts → `incident-manager` webhook, group_wait 10s, group_interval 1m, repeat 1h
- **Receivers:**
  - Discord: `webhook_url_file` points to the mounted Secret; template `discord.tmpl` with IST times and runbook links
  - Webhook: `http://incident-manager.incidentlens.svc:8004/webhooks/alertmanager`, bearer token via `credentials_file`
- `alertmanagerSpec.secrets`: `alertmanager-discord`, `incident-manager-webhook`.
- **CI checks:** `amtool check-config`, the routing test (`--verify.receivers`) and a message-render preview.

---

## 7. Errors encountered and their fixes

Phase 1–2 problems are recorded in each guide's Troubleshooting section, plus these lasting quirks:
- The Alloy chart's `rbac.clusterRules: []` breaks the template; keep at least one rule.
- opentelemetry-instrumentation-fastapi 0.66b3 emits the **old** attribute names (`http.status_code`), so TraceQL queries must use those.

**Phase 3 onwards:**

| # | Problem | Fix |
|---|---|---|
| 1 | Reverting a deploy commit triggered CI, which redeployed over the rollback | CI `paths-ignore: deploy/helm/values/**` on push (PR #6) |
| 2 | Discord Secret came out empty, then 1 char, then 459 chars (Ctrl+V doesn't work in `Read-Host -AsSecureString`; the clipboard still held the code block) | `New-DiscordSecret` function that reads the clipboard and validates the URL |
| 3 | `kubectl create --raw` to the Alertmanager API returned UnsupportedMediaType | Use `amtool alert add` inside the pod, with `--start` |
| 4 | Pausing only a child Argo app was undone by the root app re-syncing it | Pause the root first; resume with `kubectl apply root-app.yaml` + patch `sync-now.yaml`. `ignoreDifferences` did NOT work |
| 5 | ServiceDown fired for one never-started pod while the service was healthy | Rule changed to per service: `sum by (namespace, service)(up) == 0` |
| 6 | Windows PowerShell 5.1 `>` writes UTF-16, which broke template files | Write files inside containers (yq writes them itself) |
| 7 | promtool float `0.4999999` | `round(..., 0.001)` in tests |
| 8 | Git Bash rewrites `/etc/...` and `-v`/`-w` paths into Windows paths | Run Docker/kubectl-exec commands with container paths from PowerShell |
| 9 | Laptop sleep (Modern Standby) froze the cluster and left gaps in metrics | Set sleep to Never during tests |
| 10 | payments left at 5m CPU overnight couldn't start after the reboot | Deleted the pod. Lesson: always restore resources after chaos tests |
| 11 | `opentelemetry-instrumentation-sqlalchemy` 0.66b3 silently does nothing on SQLAlchemy 2.1 | Pinned SQLAlchemy 2.0.59 (caught by a test that looks for SQL spans) |
| 12 | `kind load` of the multi-arch `postgres` image failed (digest not found) | Not needed: the node pulls from Docker Hub |
| 13 | Test cleanup failed after adding `incident_alerts` (TRUNCATE + foreign key) | Truncate all 3 tables together |
| 14 | Migration 0002 first dropped the default on `incidents.source`, so the previous code couldn't insert rows | The default is kept (rollback-safe); test added; live DB fixed with `ALTER ... SET DEFAULT 'manual'` |
| 15 | Incident titles repeated the service name; "a outage" | Prefix only if the summary lacks the service name; correct article |
| 16 | CI only: `started_at` ≠ `created_at` by 7 µs (2 clock reads; Windows' coarse clock hid it) | One clock reading in `new_incident` |
| 17 | Gap: ImagePullFailure ignored init containers | Second half of the rule using `kube_pod_init_container_status_waiting_reason`, service from the pod name |
| 18 | Long `sleep` in Bash is blocked by the harness | Use until-loops that wait on the real condition |

---

## 8. Current task and exact next steps

**Status:** Milestone 4.3 is complete, merged and deployed (2026-12-06). Waiting for the user's
go-ahead to start Milestone 4.4.

**Next steps (CLAUDE.md workflow):**
1. Start of session:
   - Start Docker Desktop if it's stopped.
   - `git pull` on `main`.
   - `kubectl --context kind-incidentlens -n argocd get applications`: expect 8 Synced/Healthy.
2. **Milestone 4.4: INSPECT** the alert runbooks in `docs/alerts.md` and `docs/slo.md`, and the incident data model.
3. **EXPLAIN and PLAN 4.4.** The proposal so far:
   - runbooks per failure type (a `docs/runbooks/` folder, linked from the alert annotations)
   - a blameless postmortem template
   - `GET /incidents/{id}/postmortem`: a Markdown draft built from the timeline, alerts, severity and MTTD/MTTR
4. **WAIT for approval**, then implement on the branch `phase-4.4-...`, verify, document, open a PR and stop.

**At the end of a working day** (the user asks what to stop):
1. Stop any port-forwards.
2. `docker desktop stop`
3. `wsl --shutdown`

---

## 9. Key decisions and things that must not be changed

### Safety and cost rules (from CLAUDE.md)
- No AWS resources, `terraform apply` or `terraform destroy` without explicit approval and a cost estimate. The user will use a **separate AWS account** for this project.
- Never commit `.env` or secrets; never put credentials in Git, values files or chat. All Secrets are made by hand with the PowerShell functions in the docs.
- AI investigation stays **read-only**. Remediation needs human approval, only allowlisted actions, and audit logs. An LLM never runs arbitrary commands.
- Every milestone follows inspect → explain → plan → **wait** → implement → verify → explain → document → commit message → **stop**.

### Operational rules
- **Always pass `--context kind-incidentlens` / `--kube-context kind-incidentlens`.**
- **Don't `helm upgrade` the services or `incidentlens-monitoring`:** Argo CD owns them, so change Git instead. Only kube-prometheus-stack, Loki, Alloy, Tempo and Argo CD are upgraded with Helm by hand.
- **Pausing Argo:**
  1. Pause: patch `incidentlens-root` with `pause-sync.yaml` **first**, then the app.
  2. Resume: `kubectl apply -f deploy/argocd/root-app.yaml`, then patch the root with `sync-now.yaml`.
  3. If you resume while new code isn't merged yet, Argo reverts to `main`.
- The root app has **no selfHeal** on purpose, so that pausing a child is possible.
- **`git pull` after every merge**, because the CI bot commits to `main`.
- The CI `paths-ignore: deploy/helm/values/**` on push must stay, or a rollback revert gets redeployed over.
- Secrets that must exist **before** `helm upgrade` of the monitoring stack: `alertmanager-discord` and `incident-manager-webhook` (monitoring). Otherwise Alertmanager hangs in ContainerCreating.
- The 2 `incident-manager-webhook` Secrets must hold the **same** token.
- Postgres reads `postgres-credentials` only on its first start. Changing a password needs `ALTER ROLE` as well.
- The StatefulSet `postgres` has `Prune=false`. Never delete PVC `data-postgres-0` unless you intend to wipe all incidents.

### Technical decisions to keep
- **Pins that matter:**
  - SQLAlchemy **2.0.x** (OTel instrumentation).
  - `postgres:19.0-trixie` in **both** the StatefulSet and the test conftest.
  - Prometheus image `prom/prometheus:v3.16.0` for promtool.
  - Alertmanager v0.35.1 for amtool.
- **Migrations:**
  - only add in one release and remove in a later one;
  - keep defaults so the previous code version still works;
  - the drift test (models vs migrations) must keep passing.
- **Status and severity are text + CHECK constraints**, not Postgres ENUMs.
- **Dedup guarantee** = the partial unique index `uq_incidents_active_dedup_key`, plus a retry on IntegrityError.
- **Classification:**
  - every new alert rule must be added to `ALERT_CATEGORIES` (a test enforces it);
  - severity only escalates automatically;
  - closing an incident is always human.
- **MTTD stays 0** until `started_at` is corrected. The chaos tests (4.6) will supply real fault start times.
- **Metric conventions:**
  - `route` label = the route pattern, never the real path (avoids high cardinality);
  - `/health`, `/ready` and `/metrics` are not counted, logged or traced.
- **The services stay independent:** each has its own code, requirements and Dockerfile, even where modules are copied.
- **Images:** tags are `sha-<7>` or `x.y.z`, never `latest`; `imagePullPolicy: IfNotPresent`. A new GHCR package starts **private** and must be made public by the user.
- **Windows notes:**
  - Use PowerShell 7 for binary output.
  - Use the clipboard or generator functions for Secrets.
  - Run Docker commands with container paths from PowerShell, not Git Bash.
## 12 December 2026

- Reviewed IncidentLens architecture and incident investigation workflow.
- Documented how evidence bundles support offline root-cause analysis.
- Continued understanding the SRE investigation and remediation lifecycle.
