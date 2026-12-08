# Chaos engineering: breaking IncidentLens on purpose

Milestone 4.6. Six controlled failure scenarios (plus one extra) that we run on the **local kind
cluster only**, to prove three things:

1. **Detection:** our alerts notice the problem, and how fast (time to detect, MTTD).
2. **Response:** the alert's runbook leads to the cause and the fix.
3. **Recovery:** everything comes back when the fault is removed, and how fast (MTTR).

Every drill so far found something real (an init container the image alert couldn't see, a
runbook command without Events, a database alert that missed a deleted pod). That is the point:
it is much cheaper to find a gap in a drill than during a real incident.

## Concepts in plain English

| Term | Meaning |
|---|---|
| **Chaos experiment / drill** | Inject one known fault, watch what the system and the alerts do, remove the fault. |
| **Fault injection** | Making a component fail on purpose: slow answers, errors, a memory leak, a bad image... |
| **Chaos switch** | A setting that turns one fault on. Ours are environment variables, `CHAOS_*`, off by default. |
| **Blast radius** | What else breaks because of the fault. Kept small on purpose: one service, one fault at a time. |
| **T0** | The moment the fault is injected. Time to detect = alert time − T0. |
| **Steady state** | What "healthy" looks like before the drill: all pods Ready, no IncidentLens alerts firing. |

## Safety rules

- **Only the local kind cluster.** The script passes `--context kind-incidentlens` on every
  call, so another cluster in your kubeconfig can never be touched. Never on shared or cloud
  infrastructure.
- **One fault at a time**, on a healthy system (no IncidentLens alert firing before you start).
- **Every fault is reversible:** `-Action Stop` gives control back to Argo CD, which puts
  everything back as it is in Git.
- **The chaos switches can't be turned on over HTTP**, only by changing a pod's environment,
  which already needs cluster access. Out-of-range values refuse to start.
- **Never in Git:** CI fails if `CHAOS_` appears in `deploy/helm/values/` (job "Helm charts"),
  because Argo CD would deploy it and break the service for real.
- Respect the error budget: no drill on a service whose budget is below 50 % ([slo.md](slo.md#error-budget-policy)).
- Afterwards, check the service is back to normal (pods Ready, alerts resolved). In 4.1 a CPU
  experiment left overnight kept payments from starting after a reboot.

## The chaos switches (payments)

payments has no database, so it is the safest place for faults inside the application.
Code: `services/payments/app/chaos.py`.

| Variable | Effect | Range |
|---|---|---|
| `CHAOS_LATENCY_MS` | Each business request waits this long first | 0–10000 |
| `CHAOS_ERROR_RATE` | This share of business requests answer `500 Internal Server Error` | 0.0–1.0 |
| `CHAOS_MEMORY_LEAK_MB_PER_MIN` | Keeps allocating memory until the container is OOMKilled (stops at 1 GB on a PC) | 0–100 |
| `CHAOS_CPU_BURN` | A separate process that spins and uses all the CPU the container may use | true/false |

How they are built, and why:

- **Only business routes** (`/payments...`): `/health`, `/ready` and `/metrics` are never
  delayed or failed, so Kubernetes and Prometheus keep seeing the pod.
- **Measured like real failures:** the faults run *after* routing (a FastAPI dependency, not a
  middleware), so `http_requests_total` and the logs show the real route (`/payments`), status
  500 and the real duration. A first version used a middleware: its errors were counted under
  `route="unmatched"`, which a test caught.
- **The CPU burn is a separate process.** A thread would also compete with the request handlers
  for Python's GIL (only one thread runs Python code at a time): on a PC `/health` went from
  8 ms to 680 ms, enough to fail the liveness probe at 250m CPU and get the pod restarted. That
  is a different failure from throttling.
- When any switch is on, payments logs at startup:
  `WARNING CHAOS EXPERIMENT ACTIVE: latency 800 ms (CHAOS_* settings, docs/chaos.md)`.

## The scenarios

| # | Scenario | Fault | Expected alert(s) |
|---|---|---|---|
| 1 | `oom` | payments leaks 30 MB/min (limit 128Mi) | `IncidentLensOOMKilled`, then `IncidentLensContainerRestarting` |
| 2 | `bad-image` | orders gets an image tag that doesn't exist | `IncidentLensImagePullFailure` |
| 3 | `cpu` | payments burns CPU (limit 250m) | `IncidentLensCPUThrottling` (after 10 min), maybe `IncidentLensHighLatency` |
| 4 | `db-connections` | A Job holds 85 of PostgreSQL's 100 connections | `IncidentLensPostgresConnectionsHigh` |
| 5 | `latency` | payments waits 800 ms per request | `IncidentLensHighLatency`, latency budget burn |
| 6 | `bad-config` | orders gets a typo in `DATABASE_HOST` | Unknown: the rolling update should keep the old pod serving. Finding out is the point |
| + | `errors` | 50 % of payments requests answer 500 | `IncidentLensHighErrorRate`, availability budget burn |

Scenario 4's Job is `deploy/chaos/db-connection-hog.yaml`. It isn't managed by Argo CD; the
script applies and deletes it, and it stops by itself after 20 minutes. It uses pgbench (part
of the postgres image): one process that opens 85 connections as role `orders` and keeps each
one busy with `SELECT pg_sleep(5)`. The database NetworkPolicy lets its label in; it still needs
the orders password like any client.

## Run a drill

All commands run in **PowerShell 7**, from the repository folder.

**1. Check the steady state.** All pods Running and Ready, no IncidentLens alert firing:

```powershell
kubectl --context kind-incidentlens -n incidentlens get pods
kubectl --context kind-incidentlens get --raw '/api/v1/namespaces/monitoring/services/monitoring-kube-prometheus-prometheus:9090/proxy/api/v1/alerts' | ConvertFrom-Json | ForEach-Object { $_.data.alerts } | Where-Object { $_.labels.alertname -like 'IncidentLens*' } | ForEach-Object { "$($_.labels.alertname) $($_.labels.service) $($_.state)" }
```

Expected: every pod `Running` with `1/1` (postgres `2/2`); the second command prints nothing.

**2. Start the fault:**

```powershell
./scripts/chaos/chaos.ps1 -Scenario latency -Action Start
```

Expected output:

```
Argo CD paused: incidentlens-root and payments
Fault injected: CHAOS_LATENCY_MS=800 on deployment/payments

T0 = 10:15:02 UTC
Expected: Every payments request waits 800 ms. IncidentLensHighLatency after ~6 min, ...
```

Why Argo CD is paused: it self-heals, so it would undo the fault within seconds. The root app
is paused first, otherwise it switches the app's sync back on after the next commit.

**3. Watch.** The alerts command from step 1 (run it every minute or so), Grafana's
**Service Overview** dashboard, Discord, and `kubectl ... get pods -w`. Open the runbook of each
alert that fires and follow it as if it were real: that tests the runbook too.

**4. Stop the fault** once the expected alert has fired (or after ~15 minutes if it doesn't):

```powershell
./scripts/chaos/chaos.ps1 -Scenario latency -Action Stop
```

Argo CD is resumed and puts the Deployment back as it is in Git; the script waits for the rollout.

**5. Report**, once the alerts have resolved (5–10 minutes later):

```powershell
./scripts/chaos/chaos.ps1 -Action Report
```

It lists the incidents opened since T0 for the scenario's services and sets their `started_at`
to T0 (actor `chaos-runner`): an alert fires minutes after the problem begins, so without this
MTTD would always be 0. `Detected`, `Recorded` and `Resolved` are times after T0.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `Scenario 'x' is still running` | The last drill wasn't stopped | `-Scenario x -Action Stop` |
| The fault disappears within seconds | Argo CD wasn't paused (e.g. you changed things by hand) | Use the script, or pause as in [gitops.md](gitops.md#pause-an-app-drills-incidents) |
| `-Action Stop` waits forever on `rollout status` | The fault is still there (Argo CD not synced yet) | `kubectl --context kind-incidentlens -n argocd get applications`; wait, or sync again |
| payments won't start: `validation error ... chaos_...` | A switch was set out of range | Fix the value, or `-Action Stop` |
| `incident-manager not reachable` in Report | Port 18004 in use, or incident-manager not ready | Close what uses the port; check `get pods` |
| The Job's pod is `CreateContainerConfigError` | Secret `orders-db-credentials` missing | [database.md](database.md#the-orders-password-milestone-45) |

## Measured

The results of each drill are added here after it runs.
