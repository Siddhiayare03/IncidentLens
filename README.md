# IncidentLens

[![CI](https://github.com/Siddhiayare03/IncidentLens/actions/workflows/ci.yaml/badge.svg?branch=main)](https://github.com/Siddhiayare03/IncidentLens/actions/workflows/ci.yaml)

IncidentLens is a cloud-native SRE and AIOps platform for detecting incidents, investigating them, finding their root cause (RCA), and fixing them safely once a human approves.

It watches a small set of sample microservices. This repository contains those services and, later, the platform around them.

> **Release 1.0.0 (2026-12-11): all six phases are complete** ([CHANGELOG.md](CHANGELOG.md)). Failures are detected, turned into incidents, investigated automatically (rule-based, evidence-backed RCA, with the free offline AI as a checked second opinion), and fixed by allowlisted actions that a person approves. Real execution was proven in two approved live tests (an inventory restart recovered in 15 s with no failed requests; a bad-image drill fixed by an approved Argo CD sync in 5 s); remediation now runs in **dry-run** again until a new approval. Hardened with image scanning, network policies and drift checks ([docs/security.md](docs/security.md)), and rebuilt from scratch in about 15 minutes ([docs/rebuild.md](docs/rebuild.md)). The paid Claude API is built in but not enabled; AWS is not built.
> Three independent FastAPI microservices that run locally, in Docker, and on a local Kubernetes cluster (kind), monitored by Prometheus and Grafana, with all logs collected in Loki, every request traced with OpenTelemetry into Tempo, and alert rules that detect failures. Every change is tested by GitHub Actions, published to GHCR, and deployed by Argo CD from Git (GitOps). Alerts are posted to Discord. Each service has SLOs with error budgets, and every alert also opens (or joins) an incident in the incident-manager service, which deduplicates, classifies severity, auto-resolves and measures MTTD/MTTA/MTTR. Orders and incidents are stored in PostgreSQL, whose own health is monitored too. Every alert links to a step-by-step runbook, and incident-manager drafts the postmortem from the incident's record. Six chaos scenarios have been run and measured, and a Locust load test measured each service's capacity. The investigator service collects the evidence for any incident (Kubernetes, metrics, logs, traces, rollouts), weighs ten known causes against it in a LangGraph workflow, and stores an evidence-backed RCA report with the incident (or says honestly that it is inconclusive). An AI second opinion can sit next to the rules' answer: every claim must cite evidence, plain code checks it, and the rules' conclusion stays official (offline fake in the local cluster; the paid Claude API is not enabled). Every new incident is investigated automatically within about a minute, and the probable cause is posted to Discord under the alert.

**See it work:** [docs/demo.md](docs/demo.md) is a 15-minute demonstration: a real fault becomes an alert, a Discord message, an incident, an RCA report, a recovery and a postmortem draft. `./scripts/demo/preflight.ps1` checks beforehand that everything is ready.

## Architecture

Everything runs locally in one kind cluster inside Docker Desktop. GitHub builds and publishes the images, and Argo CD deploys them from Git. Solid arrows are requests; dotted arrows are telemetry or optional paths.

```mermaid
flowchart LR
    dev(["Developer"]) -->|"pull request / merge"| ci["GitHub Actions CI<br/>tests, Helm, promtool, Trivy"]
    ci -->|"push images sha-commit"| ghcr[("GHCR<br/>container images")]
    ci -->|"commit new image tag"| repo[("Git repository<br/>deploy/")]

    subgraph kind["kind cluster incidentlens - local, Docker Desktop"]
        subgraph nsargo["namespace argocd"]
            argo["Argo CD<br/>app of apps, 11 apps"]
        end

        subgraph nsapp["namespace incidentlens - NetworkPolicy: ingress default-deny"]
            traffic["traffic-generator<br/>about 1 req/s"]
            orders["orders :8001"]
            payments["payments :8002"]
            inventory["inventory :8003"]
            im["incident-manager :8004<br/>incidents, dedup, severity,<br/>MTTD/MTTR, postmortems"]
            pg[("PostgreSQL<br/>incidents + orders")]
            inv["investigator :8005<br/>LangGraph RCA, read-only"]
            rem["remediator :8006<br/>allowlist, human approval,<br/>dry-run"]
        end

        subgraph nsmon["namespace monitoring"]
            prom["Prometheus<br/>SLOs + alert rules"]
            am["Alertmanager"]
            alloy["Alloy collector"]
            loki["Loki - logs"]
            tempo["Tempo - traces"]
            graf["Grafana dashboards"]
        end

        k8s(["Kubernetes API"])
    end

    discord(["Discord channel"])
    human(["On-call engineer"])

    repo -->|"polls Git"| argo
    argo -->|"syncs Helm charts"| nsapp
    ghcr -.->|"images pulled"| nsapp

    traffic --> orders & payments & inventory
    orders --> pg
    im --> pg

    nsapp -.->|"/metrics scraped"| prom
    nsapp -.->|"JSON logs + OTLP traces"| alloy
    alloy --> loki & tempo
    prom & loki & tempo --> graf

    prom -->|"firing alerts"| am
    am -->|"alert + runbook link"| discord
    am -->|"webhook"| im

    inv -->|"new incidents in,<br/>RCA report out"| im
    inv -.->|"read evidence"| k8s & prom & loki & tempo
    inv -->|"probable cause"| discord

    rem -->|"propose fix,<br/>report result"| im
    rem -->|"proposal + outcome"| discord
    human -->|"approve / reject<br/>remediate.ps1"| im
    rem -.->|"only after approval:<br/>restart or Argo CD sync"| k8s & argo
    discord -.-> human
```

**One incident, end to end** (the [15-minute demo](docs/demo.md) shows this live):

```mermaid
sequenceDiagram
    autonumber
    participant S as Service
    participant P as Prometheus
    participant A as Alertmanager
    participant D as Discord
    participant IM as incident-manager
    participant I as investigator
    participant R as remediator
    actor H as On-call engineer

    S-->>P: /metrics scraped every 30 s
    P->>P: alert rule goes pending, then firing
    P->>A: firing alert
    A->>D: alert message with runbook link
    A->>IM: POST /webhooks/alertmanager
    IM->>IM: one incident per service, severity classified
    I->>IM: every 30 s: new incident without an RCA?
    I->>I: collect evidence (Kubernetes, metrics, logs, traces), test 10 known causes
    I->>IM: store RCA report (cause, confidence, evidence)
    I->>D: probable cause
    R->>IM: every 15 s: RCA with an allowlisted fix? Propose it
    R->>D: proposal
    H->>IM: approve (remediate.ps1, approval token)
    R->>IM: claim the approved action
    R->>R: pre-checks, then dry run (real run: one restart or Argo CD sync)
    R->>IM: result and audit entry
    R->>D: outcome
    P->>A: alert resolved
    A->>IM: resolved, so the incident auto-resolves (MTTR recorded)
    H->>IM: GET postmortem draft
```

Design rules behind the diagram:

- **The core works without AI.** Detection, incidents and the rule-based RCA need no LLM. The AI is an optional, evidence-checked second opinion (an offline fake locally; the paid API is not enabled).
- **The investigator is read-only.** It can read the cluster and write only its report.
- **Remediation is separate.** It uses an allowlist of fixed actions, needs a human approval for each one, and is guarded by RBAC, an admission policy and an audit log. It runs in dry-run by default.
- **Pull, not push.** incident-manager doesn't call the investigator or the remediator; they ask it for work. Recording incidents never depends on them.
- **Git is the source of truth.** Argo CD deploys from Git and undoes manual changes (self-heal).

Details for each part: [docs/architecture.md](docs/architecture.md).

## Services

| Service | Port | What it does | Endpoints |
|---|---|---|---|
| Orders | 8001 | Creates and lists orders, stored in PostgreSQL ([docs/database.md](docs/database.md#orders-on-postgresql-milestone-45)) | `POST /orders`, `GET /orders?limit=&offset=`, `GET /orders/{id}` |
| Payments | 8002 | Records payments for orders | `POST /payments`, `GET /payments`, `GET /payments/{id}` |
| Inventory | 8003 | Tracks stock levels (starts with 3 sample items) | `GET /inventory`, `GET /inventory/{item_id}`, `PUT /inventory/{item_id}` |
| Investigator | 8005 | Investigates an incident: evidence from Kubernetes, Prometheus, Loki and Tempo, rule-based hypotheses, an RCA report stored in incident-manager, and an optional, evidence-checked AI second opinion. Read-only towards the cluster ([docs/investigator.md](docs/investigator.md)) | `POST /investigations`, `POST /investigations/evidence` |
| Remediator | 8006 | Proposes an allowlisted fix when an RCA names a cause with one, and carries out fixes **a person approved** (dry run for now: checks and reports, changes nothing). No endpoint can trigger an action ([docs/remediation.md](docs/remediation.md)) | `GET /actions` (the allowlist) |
| Incident Manager | 8004 | Records incidents and their timelines in PostgreSQL; turns alerts into incidents ([docs/incident-manager.md](docs/incident-manager.md)) | `POST /incidents`, `GET /incidents`, `GET /incidents/{id}`, `PATCH /incidents/{id}`, `POST /incidents/{id}/notes`, `GET /incidents/stats`, `POST /webhooks/alertmanager`, `POST`/`GET /incidents/{id}/rca`, remediations: `POST /incidents/{id}/remediations`, `GET /remediations`, `POST /remediations/{id}/approve` |

Every service also has `GET /health` (liveness: is it working?), `GET /ready` (readiness: can it take requests?), `GET /metrics` (numbers for Prometheus), plus interactive API docs at `http://localhost:<port>/docs`. There is no page at `/` itself, so `http://localhost:8001/` returns `{"detail":"Not Found"}`.

See [docs/architecture.md](docs/architecture.md) for how the services are designed, and [docs/security.md](docs/security.md) for how they are protected (and what isn't yet).

## Project structure

```
IncidentLens/
├── README.md                 This file
├── CLAUDE.md                 Project instructions for Claude Code
├── SECURITY.md               How to report a security problem (points to docs/security.md)
├── CHANGELOG.md              What changed in each release
├── .github/workflows/
│   ├── ci.yaml               CI: tests, Helm, alert-rule and Alertmanager checks, Docker builds, deploy
│   └── image-tags.yaml       Checks that every image tag in deploy/helm/values/ exists in GHCR
├── docs/
│   ├── architecture.md       Architecture notes
│   ├── kubernetes.md         Step-by-step local Kubernetes guide
│   ├── helm.md               Helm: install, upgrade, rollback
│   ├── observability.md      Prometheus, Grafana, Alertmanager
│   ├── alerts.md             Alert rules and how they are tested
│   ├── runbooks/             One step-by-step runbook per alert + the incident-response procedure
│   ├── postmortems/          Postmortem template, guide, and completed postmortems
│   ├── notifications.md      Discord notifications: setup, test, silence, troubleshoot
│   ├── logging.md            Structured logs, Loki, Alloy, LogQL
│   ├── tracing.md            OpenTelemetry traces, Tempo, TraceQL
│   ├── ci-cd.md              GitHub Actions: what CI checks, pull request workflow, images
│   ├── gitops.md             Argo CD: deploy, roll back, pause, troubleshoot
│   ├── slo.md                SLIs, SLOs, error budgets, burn-rate alerts
│   ├── incident-manager.md   Incident API, lifecycle, webhook, postmortem drafts, RCA reports, data model
│   ├── database.md           PostgreSQL: passwords, orders database, metrics, psql, backups
│   ├── chaos.md              Chaos scenarios: safety rules, chaos switches, how to run a drill, results
│   ├── load-testing.md       Locust load tests: how to run, measured capacity per service
│   ├── investigator.md       Incident investigation (Phase 5): evidence, rules, RCA reports, security
│   ├── evaluation.md         How often the investigator is right: labels, replay, AI guard, results
│   ├── remediation.md        Controlled remediation (C4): allowlist, approval, pre-checks, audit, setup
│   ├── network.md            NetworkPolicies: which pod may talk to which, how to test and change a rule
│   ├── security.md           Security overview: the layers, secrets inventory, checks, known gaps
│   ├── rebuild.md            Rebuild from scratch: one ordered checklist from an empty PC to a green preflight
│   └── demo.md               The 15-minute end-to-end demo: preflight, drill, RCA, recovery, postmortem
├── deploy/
│   ├── kind/kind-config.yaml Local cluster definition
│   ├── argocd/               Argo CD settings, AppProject, root app, apps/ (services, postgres, monitoring, traffic, network policies)
│   ├── postgres/             PostgreSQL StatefulSet (+ metrics exporter), Service, first-start script, provisioning Job, NetworkPolicy
│   ├── traffic/              Synthetic traffic generator (keeps the SLIs measurable)
│   ├── network/              NetworkPolicies: no pod accepts connections except the ones listed (docs/network.md)
│   ├── chaos/                Chaos scenario resources (database connection hog Job), applied only during drills
│   ├── loadtest/             Locust Job, applied only during load tests
│   ├── helm/
│   │   ├── incidentlens-service/     Shared Helm chart (Deployment, Service, ServiceMonitor)
│   │   ├── incidentlens-monitoring/  Grafana dashboards, alert rules and SLO rules (with promtool tests)
│   │   └── values/                   Per-service settings (image, port)
│   └── monitoring/
│       ├── kube-prometheus-stack-values.yaml  Our settings for the monitoring stack (incl. Alertmanager → Discord)
│       ├── alertmanager-tests/                Sample alerts to preview the Discord message
│       ├── loki-values.yaml                   Our settings for Loki (log storage)
│       ├── alloy-values.yaml                  Our settings for Alloy (log + trace collector)
│       └── tempo-values.yaml                  Our settings for Tempo (trace storage)
├── scripts/
│   ├── generate-traffic.ps1  Sends test traffic to the services
│   ├── chaos/chaos.ps1       Starts, stops and reports a chaos scenario on the local cluster
│   ├── loadtest/loadtest.ps1 Runs a Locust load test in the cluster and prints a capacity table
│   ├── llm/show-prompt.ps1   Shows the AI request for an incident, its size and cost (sends nothing)
│   ├── eval/run-eval.ps1     Scores the investigator against the labels; writes eval/results.md
│   ├── remediation/remediate.ps1  List, show, propose, approve or reject a remediation
│   ├── demo/preflight.ps1    Read-only check of the whole system before a demo (PASS / WARN / FAIL)
│   ├── gitops/wait-for-deploy.ps1  Waits until Argo CD runs a Git commit everywhere
│   ├── setup/new-cluster-secrets.ps1  Creates all Secrets for a new cluster (random values, never shown)
│   ├── gitops/compare-helm-values.py  Do Argo CD's live Helm values still match Git? (key names only)
│   └── ci/check-image-tags.sh  Used by CI: do the image tags in deploy/helm/values/ exist?
├── eval/                     Investigator evaluation: labels.yaml (ground truth), snapshots/ (frozen
│                             evidence of real incidents), synthetic/ (hand-built cases), results.md
├── loadtest/                 Locust test (locustfile.py), its pytest tests and requirements
└── services/
    ├── orders/
    │   ├── app/              Application code
    │   │   ├── main.py       Creates the FastAPI app; /health, /ready, /metrics
    │   │   ├── config.py     Reads and validates settings from environment variables
    │   │   ├── metrics.py    Prometheus metric definitions
    │   │   ├── middleware.py Times, counts and logs every request
    │   │   ├── logging_config.py  JSON (or text) log formatting, with trace_id
    │   │   ├── tracing.py    OpenTelemetry tracing setup
    │   │   ├── models.py     Pydantic models (valid request/response shapes)
    │   │   ├── routes.py     Business endpoints (/orders)
    │   │   └── storage.py    Order storage in PostgreSQL (since 4.5; db.py, db_models.py, migrations/)
    │   ├── tests/            pytest tests
    │   ├── Dockerfile        How to build the container image
    │   ├── .dockerignore     Files kept out of the image
    │   ├── .env.example      Example settings (copy to .env)
    │   ├── requirements.txt      Runtime dependencies
    │   ├── requirements-dev.txt  Runtime + test dependencies
    │   └── pyproject.toml    pytest configuration
    ├── payments/             Same layout, plus chaos switches for drills (app/chaos.py)
    ├── inventory/            Same layout
    ├── investigator/         Same layout, plus evidence collectors (app/collectors/: Kubernetes,
    │                         Prometheus, Loki, Tempo), the evidence model (app/evidence.py), the
    │                         rule catalogue (app/rules.py), the LangGraph workflow (app/graph.py),
    │                         the RCA report (app/report.py) and the AI second opinion (app/llm/:
    │                         prompt, clients none/fake/anthropic, answer format, guard, budget),
    │                         and the evaluation (app/evaluate.py, app/eval_synthetic.py)
    ├── remediator/           Same layout, plus the allowlist (app/actions.py), pre- and recovery
    │                         checks (app/checks.py), the executor and the pull loop
    │                         (app/executor.py, app/loop.py), API clients and Discord messages
    └── incident-manager/     Same layout, plus PostgreSQL access (db.py, db_models.py),
                              Alembic migrations (migrations/) and business rules (incidents.py,
                              remediations.py)
```

## Prerequisites

- Windows with PowerShell
- Python 3.12 (`python --version` should print `Python 3.12.x`)
- Docker Desktop (running) for the Docker steps

## 1. Set up the Python environment (once)

Run these from the `IncidentLens` folder:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r services\orders\requirements-dev.txt -r services\payments\requirements-dev.txt -r services\inventory\requirements-dev.txt
```

What these do:
- `python -m venv .venv` creates a **virtual environment**, a private folder of Python packages for this project only, so it doesn't clash with other projects.
- `Activate.ps1` switches your terminal to use it. Your prompt will start with `(.venv)`. Run this again each time you open a new terminal.
- `pip install -r ...` installs the packages listed in each service's requirements file.

One shared virtual environment is used for local development because all three services use the same versions. Each Docker image still installs only its own service's `requirements.txt`.

## 2. Run the tests

Each service is tested from its own folder:

```powershell
cd services\orders
pytest
cd ..\payments
pytest
cd ..\inventory
pytest
cd ..\..
```

**orders** (since 4.5) and **incident-manager** need **Docker Desktop running**: their tests start a throwaway PostgreSQL container. incident-manager has its own packages: see [docs/incident-manager.md](docs/incident-manager.md#tests).

Expected output (Orders shown):

```
63 passed in 21.40s
```

The tests check successful requests, invalid input (HTTP 422), missing records (HTTP 404), the health endpoint, metrics, log format and tracing; for orders also paging, the database being down (HTTP 503) and the migrations. Each test starts with empty data, so tests can't affect each other.

## 3. Run a service locally

**orders needs a database** (since Milestone 4.5). Start a throwaway PostgreSQL container first, with the same names as in the cluster (its data is lost when it's removed):

```powershell
docker run -d --name orders-db -p 5432:5432 -e POSTGRES_USER=orders -e POSTGRES_PASSWORD=local-dev-only -e POSTGRES_DB=orders postgres:19.0-trixie
Copy-Item services\orders\.env.example services\orders\.env    # then set DATABASE_PASSWORD=local-dev-only in it
```

Then:

```powershell
cd services\orders
python -m app.migrate                       # creates the orders table
uvicorn app.main:app --port 8001 --reload
```

payments and inventory need no database: just `uvicorn` in their folder.

- `uvicorn` is the web server that runs the FastAPI app.
- `app.main:app` means "the variable `app` inside `app/main.py`".
- `--reload` restarts the server automatically when you save a code change (development only).

Expected output:

```
INFO:     Uvicorn running on http://127.0.0.1:8001 (Press CTRL+C to quit)
INFO:     Application startup complete.
```

To run all three at once, open three terminals (activate `.venv` in each), and use port `8002` in `services\payments` and `8003` in `services\inventory`. Press `Ctrl+C` to stop a service.

### Check that it works

In another terminal:

```powershell
Invoke-RestMethod http://localhost:8001/health
```

Expected output:

```
status service version
------ ------- -------
ok     orders  1.0.0
```

Try the business endpoints:

```powershell
# Create an order
Invoke-RestMethod -Method Post -Uri http://localhost:8001/orders -ContentType 'application/json' -Body '{"customer_id":"cust-001","item_id":"item-001","quantity":2}'

# Make a payment (amount is sent as a string so it stays exact)
Invoke-RestMethod -Method Post -Uri http://localhost:8002/payments -ContentType 'application/json' -Body '{"order_id":"ord-001","amount":"499.99"}'

# Look at stock
Invoke-RestMethod http://localhost:8003/inventory
```

Or open `http://localhost:8001/docs` in a browser and use the **Try it out** buttons.

payments and inventory keep their data in memory, so it is lost when they restart. orders keeps it in PostgreSQL (`docker rm -f orders-db` when you're done).

## 4. Build and run with Docker

Make sure Docker Desktop is running, then from the `IncidentLens` folder:

```powershell
docker build -t incidentlens-orders:0.5.0 services\orders
docker build -t incidentlens-payments:0.5.0 services\payments
docker build -t incidentlens-inventory:0.5.0 services\inventory
```

- `docker build` follows the `Dockerfile` in that folder to create an **image**, a packaged copy of the service and everything it needs.
- `-t name:tag` gives the image a name and a version.

Run a container from an image:

```powershell
docker run -d --rm --name payments -p 8002:8002 incidentlens-payments:0.5.0
Invoke-RestMethod http://localhost:8002/health
docker logs payments
docker stop payments
```

(orders also needs its database and `DATABASE_*` settings, so it's easiest to run it with `uvicorn` as above, or in the cluster.)

- `-d` runs it in the background. `--rm` deletes the container when it stops.
- `-p 8002:8002` connects port 8002 on your computer to port 8002 in the container.
- `docker logs` shows what the service printed. `docker stop` stops it.

The containers run as a normal user (`appuser`), not as root, which limits the damage if a service is ever compromised.

## 5. Run on local Kubernetes

Setting up a whole new cluster (or rebuilding one)? Follow **[docs/rebuild.md](docs/rebuild.md)**, one ordered checklist. See **[docs/kubernetes.md](docs/kubernetes.md)** for the full guide: it explains the concepts, the commands, the expected output and the troubleshooting steps. The short version:

```powershell
kind create cluster --config deploy/kind/kind-config.yaml
# 1. Install the monitoring stack (it creates the Grafana password and the ServiceMonitor type):
#    see docs/observability.md, "Install the monitoring stack", steps 1-2.
#    It needs the Discord webhook Secret first: docs/notifications.md, step 1.
# 2. Install Argo CD, then hand it the repository:
helm upgrade --install argocd oci://ghcr.io/argoproj/argo-helm/argo-cd --version 10.20.4 -n argocd --create-namespace -f deploy/argocd/argocd-values.yaml --kube-context kind-incidentlens --wait
kubectl --context kind-incidentlens create namespace incidentlens
kubectl --context kind-incidentlens apply -f deploy/argocd/project.yaml -f deploy/argocd/root-app.yaml
kubectl --context kind-incidentlens -n argocd get applications
```

**Argo CD** deploys the services (and the dashboards and alert rules) from Git: the Helm chart in `deploy/helm/` plus each service's values file. The cluster downloads the images from the GitHub Container Registry (`ghcr.io/siddhiayare03/incidentlens-<service>`), where CI publishes them. [docs/helm.md](docs/helm.md) explains the chart.

## 6. GitOps: how changes reach the cluster

Merge a pull request → CI tests it, builds and pushes the images, and commits the new image tag into `deploy/helm/values/` → **Argo CD** notices (within ~3 minutes) and rolls it out. Rolling back is `git revert` of that commit. Manual changes made with `kubectl` are undone automatically (*self-heal*), so the cluster always matches Git.

```powershell
kubectl --context kind-incidentlens -n argocd port-forward svc/argocd-server 8080:80
# open http://localhost:8080 (user: admin, password: see docs/gitops.md)
```

Full guide, including deploying, rolling back, pausing an app and troubleshooting: **[docs/gitops.md](docs/gitops.md)**.

## 7. Monitoring

Prometheus scrapes every service's `/metrics` endpoint. Grafana shows the **IncidentLens: Service Overview** dashboard: request rate, error rate, P95/P99 latency, restarts, memory, CPU throttling and business metrics. Each service has **SLOs** (99.5 % of requests succeed, 99 % within 0.5 s, over 7 days) with error budgets and burn-rate alerts, shown on the **IncidentLens: SLOs and error budgets** dashboard ([docs/slo.md](docs/slo.md)); a small in-cluster generator keeps synthetic traffic flowing. Sixteen alert rules (service down, error rate, latency, OOM, bad image, error budget burn, database down or out of connections, incident webhook failing...) fire into Alertmanager, which posts them to a Discord channel (🔴 when they fire, ✅ when they clear) and sends them to incident-manager, which opens and resolves incidents ([docs/incident-manager.md](docs/incident-manager.md#alertmanager-webhook)). See **[docs/alerts.md](docs/alerts.md)** for the alerts and how to test them, **[docs/runbooks/](docs/runbooks/README.md)** for what to do when one fires, and **[docs/notifications.md](docs/notifications.md)** for the Discord setup.

```powershell
.\scripts\generate-traffic.ps1          # send test traffic
kubectl --context kind-incidentlens -n monitoring port-forward svc/monitoring-grafana 3000:80
# open http://localhost:3000 (user: admin, password: see docs/observability.md)
```

Full guide, including installation, PromQL examples and troubleshooting: **[docs/observability.md](docs/observability.md)**.

## 8. Logs

Every container's logs (and Kubernetes events) are collected by Alloy into Loki. The services write one JSON object per log line, so you can filter on fields such as `level`, `status` or `route`. Search them in Grafana: the **Logs (Loki)** row of the Service Overview dashboard, or **Explore → Loki**, e.g. `{namespace="incidentlens"} | json | status >= 400`.

Full guide, including installation, LogQL examples and troubleshooting: **[docs/logging.md](docs/logging.md)**.

## 9. Traces

Every request becomes a **trace**: a timed tree of steps (the request itself, plus one business step such as `orders.create`). The services send traces with OpenTelemetry to Alloy, which forwards them to Tempo. Log lines written during a request carry its `trace_id`, so in Grafana you can jump from a log line to its trace (**View trace**) and back (**Logs for this span**). See the **Traces (Tempo)** row of the Service Overview dashboard, or **Explore → Tempo**, e.g. `{ span.http.status_code >= 400 }`.

Full guide, including installation, TraceQL examples and troubleshooting: **[docs/tracing.md](docs/tracing.md)**.

## 10. Continuous Integration

Every push to `main` and every pull request runs `.github/workflows/ci.yaml` on GitHub Actions: the tests of all three services, Helm chart checks, the alert-rule tests, the Alertmanager configuration check and the Docker builds (the badge at the top shows the latest result). Make changes on a branch, open a pull request, and merge when all checks are green:

```powershell
git switch -c my-change
git add .; git commit -m "Describe the change"
git push -u origin my-change
gh pr create --fill
gh pr checks --watch
```

Images are published to GHCR by CI: every commit on `main` as `sha-<commit>`, and every release tag `v1.2.3` as `1.2.3` (never `latest`). After each merge, CI's Deploy job commits the new tag for Argo CD, so run `git pull` before starting new work.

Full guide, including releasing a version and fixing a failed run: **[docs/ci-cd.md](docs/ci-cd.md)**.

## Configuration

Settings are read from environment variables. For local runs they can also come from a `.env` file in the service folder:

```powershell
Copy-Item services\orders\.env.example services\orders\.env
```

| Variable | Default | Meaning |
|---|---|---|
| `SERVICE_NAME` | service folder name | Name reported by `/health` |
| `SERVICE_VERSION` | `0.5.0` | Version reported by `/health` |
| `LOG_LEVEL` | `INFO` | One of `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` |
| `LOG_FORMAT` | `text` | `text` (readable) or `json` (one JSON object per line, for Loki; set by the Helm chart in Kubernetes) |
| `TRACING_ENABLED` | `false` | Send OpenTelemetry traces (`true` in Kubernetes) |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | (not set) | Where to send traces; `http://alloy.monitoring.svc:4318` in Kubernetes |

Settings are checked when the service starts: an invalid value stops the service straight away with a clear error. `.env` files are ignored by Git, so never put real secrets in `.env.example`.

## Troubleshooting

| Problem | Cause | Fix |
|---|---|---|
| `Activate.ps1 cannot be loaded because running scripts is disabled` | PowerShell blocks scripts by default | Run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once, then try again |
| `pytest` or `uvicorn` is not recognized | The virtual environment is not active | Run `.\.venv\Scripts\Activate.ps1` from the `IncidentLens` folder |
| `ModuleNotFoundError: No module named 'app'` | The command was run from the wrong folder | `cd` into the service folder (e.g. `services\orders`) first |
| `[Errno 10048] ... address already in use` | Something else is using that port | Stop the other service or container (`docker ps`, then `docker stop <name>`) |
| `ValidationError ... log_level` at startup | `LOG_LEVEL` has an invalid value | Use one of the allowed values, or remove the variable |
| `error during connect` / `cannot find the file specified` with Docker | Docker Desktop is not running | Start Docker Desktop and wait until it says "running" |
| HTTP 422 response | The request body failed validation | Read the `detail` field in the response; it names the field that is wrong |

## Roadmap

1. Local Application Foundation ✅
2. Kubernetes and Observability ✅
3. CI/CD and GitOps ✅ (CI, image publishing, GitOps with Argo CD, Discord notifications)
4. SRE and Incident Management ✅ ( SLOs and error budgets ✅, incident manager + PostgreSQL ✅, alerts → incidents ✅, runbooks and postmortems ✅, orders on PostgreSQL ✅; chaos scenarios run and measured ✅: [docs/chaos.md](docs/chaos.md); load tests and capacity ✅: [docs/load-testing.md](docs/load-testing.md))
5. AI Investigation Engine ✅ (evidence collection ✅, rule-based RCA workflow ✅ [docs/investigator.md](docs/investigator.md), AI second opinion with an offline fake ✅, automatic investigation + Discord summary ✅; the real Claude API is built in but not enabled: paid, needs approval)
6. Evaluation and Controlled Remediation ✅ (evaluation ✅ [docs/evaluation.md](docs/evaluation.md): ground-truth labels, replay on frozen evidence, AI guard measured; controlled remediation ✅ [docs/remediation.md](docs/remediation.md): proposals, human approval, pre-checks, append-only audit, execution permissions guarded by an admission policy and a disabled-by-default Argo CD account; two approved live tests succeeded, back in dry-run)
7. Hardening ✅ (C5: image scanning gate, drift checks, network policies [docs/network.md](docs/network.md), security overview [docs/security.md](docs/security.md), rebuild test [docs/rebuild.md](docs/rebuild.md))

**Release 1.0.0** marks the end of this roadmap. Possible next steps: egress network policies, signed images, Dependabot, branch protection, and the postponed AWS deployment (see [security.md](docs/security.md#known-limitations)).
