# Investigator (Phase 5)

The investigator does the first part of an incident investigation for us: it **collects the
evidence**. Given an incident, it reads what happened from every source we have (Kubernetes,
metrics, logs, traces, recent rollouts) and returns it as a numbered list of facts.

- Code: [`services/investigator/`](../services/investigator/), port **8005**
- Deployed by: Argo CD, chart [`incidentlens-service`](../deploy/helm/incidentlens-service/) with
  [`values/investigator.yaml`](../deploy/helm/values/investigator.yaml)
- **Read-only.** It never changes anything: not the cluster, not the incident.

Phase 5 is built in steps:

| Milestone | Adds | AI? |
|---|---|---|
| **5.1** (this) | Evidence collectors and `POST /investigations/evidence` | No |
| 5.2 | A LangGraph workflow: hypotheses from rules, checked against the evidence, an RCA report saved to the incident | No |
| 5.3 | Claude reasons over the same evidence (structured output, every claim cites evidence IDs) | Yes |
| 5.4 | Automatic investigation of every new incident, Discord summary, chaos drills as test cases | Yes |

## Concepts in plain English

| Term | Meaning |
|---|---|
| **RCA** | Root cause analysis: *why* did it break, not just *what* broke. |
| **Evidence** | One fact with its source, e.g. "payments was OOMKilled at 10:05 (exit code 137)". Each gets an ID (E1, E2…) so a report can cite it. |
| **Signal** | The collector's first judgement of a fact: `abnormal` (outside the usual range), `normal` (checked, nothing unusual — this rules causes *out*), `info` (context). |
| **Investigation window** | The time range looked at: from 30 minutes **before** the incident started (causes often come first: a rollout, a slow memory climb) until 10 minutes after it resolved, or now. At most 6 hours. |
| **ServiceAccount / Role** | The pod's identity for the Kubernetes API, and what it may do. The investigator's Role allows only `get` and `list`. |

## What it collects

| Source | Evidence (`kind`) | Abnormal when |
|---|---|---|
| incident-manager | `incident.summary`: title, severity, the alerts and their times | – (context) |
| Kubernetes | `k8s.workload`: pods wanted / ready / on the newest version, rollout conditions | fewer ready than wanted, rollout not finished or stuck |
| | `k8s.pods`: per container: waiting reason, restarts, last termination (OOMKilled, exit code) | `ImagePullBackOff`, `CrashLoopBackOff`, `CreateContainerConfigError`…; a restart inside the window |
| | `k8s.events`: the service's events in the window, grouped | any `Warning` event |
| | `k8s.rollouts`: the last versions (ReplicaSets), and **what changed** in the newest one (image, environment, resources) | a new version created inside the window |
| Prometheus | `metric.scrape_up`, `request_rate`, `error_ratio`, `latency_p95`, `cpu_vs_limit`, `cpu_throttling`, `memory_vs_limit`, `restarts` | the same thresholds as the alert rules: 5xx > 5 %, P95 > 0.5 s, memory > 90 %, throttled > 50 %, a restart, traffic dropping to 0 |
| | `metric.postgres_up`, `postgres_connections` (for postgres, orders and incident-manager) | `pg_up` 0, connections > 80 % |
| Loki | `logs.errors`: error and warning lines, grouped by message template (IDs and numbers replaced) | any ERROR / CRITICAL / FATAL line |
| Tempo | `traces.problems`: failed or slow (> 500 ms) requests, the slowest with their trace IDs | any |

Metrics are not copied point by point: each keeps the **average before** the incident started,
the **max (or min) during** it, and the latest value. "Memory 41 % before, up to 99 % during"
is what an engineer would look for in Grafana.

Every item has a `query`: the exact PromQL, LogQL, TraceQL or Kubernetes API path, so a person
can check it by hand.

### Design decisions

- **One failing source doesn't fail the investigation.** If Loki is down, the bundle has
  everything else plus `"errors": [{"collector": "loki", ...}]`. Missing evidence is reported,
  never hidden: a report must not say "no errors in the logs" when the logs couldn't be read.
- **The collectors run at the same time** (asyncio), so an investigation takes as long as the
  slowest source, ~1 second, not the sum.
- **Noise is filtered at the source:** 4xx access lines and "... not found" warnings are the
  client's mistakes (the traffic generator asks for a missing order on purpose); errors and
  warnings are separate Loki queries so warnings can never push errors out of Loki's line limit.
- **Dependencies:** orders and incident-manager store their data in PostgreSQL, so their
  investigations also look at postgres' metrics and logs (`DEPENDENCIES` in
  `app/collectors/base.py`).
- **`/ready` doesn't check the sources:** if Prometheus is down the investigator still works
  (that source is reported missing); taking it out of service would hurt exactly during incidents.

## Security

| Rule | How |
|---|---|
| Read-only | The Role allows `get`, `list` on pods, events, deployments, replicasets, statefulsets; nothing else. The HTTP clients only send `GET` (a test checks it) |
| One namespace | A Role (namespaced), not a ClusterRole: it can't see `monitoring`, `argocd` or `kube-system` |
| No secrets | Secrets, ConfigMaps, `pods/log` and `pods/exec` are not in the Role. Environment variables with secret-looking names (`PASSWORD`, `TOKEN`, `KEY`…) are shown as `<hidden>` in the rollout diff, and values from Secrets are never read |
| Token only where needed | The chart now gives pods **no** API token by default (`automountServiceAccountToken: false`); only the investigator turns it on. The token is re-read on every request, because Kubernetes rotates it |

Check the permissions yourself (expected: `yes`, then `no`, `no`, `no`):

```powershell
$sa = 'system:serviceaccount:incidentlens:investigator'
kubectl --context kind-incidentlens auth can-i list pods -n incidentlens --as $sa
kubectl --context kind-incidentlens auth can-i get secrets -n incidentlens --as $sa
kubectl --context kind-incidentlens auth can-i delete pods -n incidentlens --as $sa
kubectl --context kind-incidentlens auth can-i list pods -n monitoring --as $sa
```

## Use it

There is no Service port-forward needed for a quick look: ask from inside the pod.

```powershell
# 1. Pick an incident (the newest first)
kubectl --context kind-incidentlens get --raw '/api/v1/namespaces/incidentlens/services/incident-manager:8004/proxy/incidents?limit=5'

# 2. Collect its evidence (replace the ID)
$id = '<incident id>'
$pod = kubectl --context kind-incidentlens -n incidentlens get pod -l app.kubernetes.io/name=investigator -o jsonpath='{.items[0].metadata.name}'
kubectl --context kind-incidentlens -n incidentlens exec $pod -- python -c "import httpx2; print(httpx2.post('http://localhost:8005/investigations/evidence', json={'incident_id': '$id'}, timeout=60).text)" > evidence.json

# 3. Read the one-line summaries
(Get-Content evidence.json | ConvertFrom-Json).evidence | ForEach-Object { "$($_.id) [$($_.signal)] $($_.summary)" }
```

Or with a port-forward and the API docs: `kubectl --context kind-incidentlens -n incidentlens port-forward svc/investigator 8005:8005`,
then open http://localhost:8005/docs → `POST /investigations/evidence` → *Try it out*.

| Answer | Meaning |
|---|---|
| 200 | The evidence bundle (sources that failed are under `errors`) |
| 404 | incident-manager has no incident with this ID |
| 422 | The ID is not a UUID |
| 502 | incident-manager could not be reached (without the incident there is nothing to investigate) |

### Run it on your PC

```powershell
cd services\investigator
python -m venv .venv; .\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
pytest                                   # 59 tests, no cluster needed (a fake world answers)
copy .env.example .env                   # points every source at localhost

# In separate windows:
kubectl --context kind-incidentlens proxy                                  # Kubernetes API on :8001
kubectl --context kind-incidentlens -n incidentlens port-forward svc/incident-manager 8004:8004
kubectl --context kind-incidentlens -n monitoring port-forward svc/monitoring-kube-prometheus-prometheus 9090:9090
kubectl --context kind-incidentlens -n monitoring port-forward svc/loki 3100:3100
kubectl --context kind-incidentlens -n monitoring port-forward svc/tempo 3200:3200

uvicorn app.main:app --port 8005 --reload
```

`kubectl proxy` uses **your** (admin) credentials, not the investigator's Role: run locally,
the code could read more than in the cluster. The code only ever sends `GET` requests.

## Metrics

| Metric | Meaning |
|---|---|
| `investigator_collector_duration_seconds{collector}` | How long each source took |
| `investigator_collector_errors_total{collector}` | Sources that could not be read: investigations running with missing evidence |
| `investigator_evidence_items_total{collector, signal}` | Evidence collected, by judgement |

Plus the usual `http_requests_total` / `http_request_duration_seconds`, logs in Loki and traces in Tempo.

## Measured (2026-12-09, kind cluster)

**Drill `bad-image` on orders** ([chaos.md](chaos.md)), investigated while the incident was open:
17 evidence items in **1.0 s**, no source errors. The cause is in the evidence four times over:

| ID | Signal | Evidence |
|---|---|---|
| E2 | abnormal | `Deployment orders: 1 unavailable. Image: ...incidentlens-orders:chaos-does-not-exist` |
| E3 | abnormal | `orders-587d945d68-l9zd7/orders waiting: ImagePullBackOff` |
| E4 | abnormal | Warning events: `Failed ... Error: ImagePullBackOff` (13x), `Failed to pull image ... NotFound` (5x) |
| E5 | abnormal | `New version (revision 44) created at 06:41:15Z ... Changed: orders: image ...:sha-f302cdc -> ...:chaos-does-not-exist` |
| E8–E14 | normal | Latency, errors, CPU, memory, restarts and the database all normal: the old pod kept serving |

It also found real but **unrelated** facts: the cluster had been started 20 minutes earlier, so
the old pod's restart (exit code 255), the migration step's DNS warnings during start-up and 3
slow requests are in the window too. Separating the cause from such noise is the job of the
verification step in 5.2: evidence alone is not a diagnosis.

**An older incident** (the 2026-12-08 orders incident that collected the bad-config, load-test
and database drills): 18 items, no errors; it showed the load test's CPU saturation (99 %
throttled, P95 2.4 s), the full database (95 % of connections, `FATAL: remaining connection
slots are reserved` in postgres' logs) and the rollouts, each with its time.

**Limitation:** `k8s.workload` and `k8s.pods` are the state **now**. Investigated after recovery,
they show a healthy service; the events and rollout history still show what happened. So
investigate while the incident is open (5.4 does it automatically when an incident opens).

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `errors: kubernetes: HTTPStatusError ... 403 Forbidden` | The Role is missing or doesn't allow that resource | `kubectl --context kind-incidentlens -n incidentlens get role,rolebinding investigator`; check `rbac.rules` in the values file |
| `errors: kubernetes: ... 401 Unauthorized` | No token in the pod (`automountToken: false`) | `serviceAccount.automountToken: true` in `values/investigator.yaml` |
| `errors: prometheus/loki/tempo: ConnectError` | The monitoring stack is down or its address changed | `kubectl --context kind-incidentlens -n monitoring get pods,svc`; the `*_URL` settings |
| `errors: ... ReadTimeout` | A source took longer than `HTTP_TIMEOUT_SECONDS` (10 s) | Usually Loki on a long window; try again, or raise the timeout |
| 502 from the API | incident-manager is down | `kubectl --context kind-incidentlens -n incidentlens get pods -l app.kubernetes.io/name=incident-manager` |
| No `metric.*` evidence for a service | The recording rule `incidentlens:pod_service:info` is missing (monitoring chart not synced) | Check the rule in Prometheus (docs/alerts.md) |
| Locally: everything fails with `ConnectError` | A port-forward or `kubectl proxy` isn't running | Start the commands above, one window each |
