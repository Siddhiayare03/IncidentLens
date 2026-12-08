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

It lists every alert of the scenario's services that started after T0, with three times after
T0: **Fired** (the alert's start), **Recorded** (when incident-manager received it) and
**Cleared**. An alert can join an incident that was already open for the same service: it is
then marked "(older incident)". On incidents the drill opened, it sets `started_at` to T0
(actor `chaos-runner`): an alert fires minutes after the problem begins, so without this MTTD
would always be 0.

Expected output (the bad-image drill):

```
Drill 'bad-image', T0 = 16:35:03 UTC: 1 alert(s). Times are after T0.

Alert                        Service Fired  Recorded Cleared Incident
-----                        ------- -----  -------- ------- --------
IncidentLensImagePullFailure orders  2m 47s 3m 07s   4m 17s  sev1 resolved (older incident)
```

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `Scenario 'x' is still running` | The last drill wasn't stopped | `-Scenario x -Action Stop` |
| The fault disappears within seconds | Argo CD wasn't paused (e.g. you changed things by hand) | Use the script, or pause as in [gitops.md](gitops.md#pause-an-app-drills-incidents) |
| `-Action Stop` waits forever on `rollout status` | The fault is still there (Argo CD not synced yet) | `kubectl --context kind-incidentlens -n argocd get applications`; wait, or sync again |
| payments won't start: `validation error ... chaos_...` | A switch was set out of range | Fix the value, or `-Action Stop` |
| `incident-manager not reachable` in Report | Port 18004 in use, or incident-manager not ready | Close what uses the port; check `get pods` |
| The Job's pod is `CreateContainerConfigError` | Secret `orders-db-credentials` missing | [database.md](database.md#the-orders-password-milestone-45) |
| After resuming Argo CD, a `CHAOS_*` variable is still on the Deployment and Argo CD says **Synced** | Argo CD's self-heal puts back fields that *differ* from Git but doesn't remove a field that was only *added* by hand (its three-way diff treats it as someone else's) | `-Action Stop` removes `CHAOS_*` itself. By hand: `kubectl --context kind-incidentlens -n incidentlens set env deployment/payments CHAOS_LATENCY_MS-` |
| Prometheus has a gap and alerts reset in the middle of a drill | The PC went to sleep (Modern Standby after 10 minutes on power, 3 on battery): the whole cluster stops | Keep the PC awake during drills (plugged in, lid open; or Settings → System → Power → Screen and sleep). Then run the drill again |
| `Report` shows an alert under "(older incident)" | Alerts of the same service join an incident that is still open | Expected. Before 4.6 a *stale* incident (its resolve lost while the cluster was off) could swallow new alerts for days; incident-manager 0.7.0 resolves such stale alerts first |

## Measured (2026-12-08, kind cluster)

Times are after T0 (the fault injected). "Recorded" = when incident-manager stored the alert.
Every IncidentLens alert was recorded about 20 seconds after it fired (Alertmanager's
`group_wait`, then the webhook).

| # | Scenario | Alerts that fired (time after T0) | Recovery after Stop |
|---|---|---|---|
| 1 | `oom` (30 MB/min) | First OOM kill at 2m52s. **`OOMKilled` 3m31s**, `ContainerRestarting` 6m31s | New pod at once; alerts clear within ~10 min |
| 2 | `bad-image` | **`ImagePullFailure` 2m47s** (recorded 3m07s) | Bad pod gone within seconds; alert cleared at 4m17s |
| 3 | `cpu` | **`CPUThrottling` 10m31s**. Throttled in 100 % of CPU periods; requests 64 ms instead of ~1 ms (below the 500 ms latency alert) | New pod at once |
| 4 | `db-connections` | `PostgresConnectionsHigh` pending at 41 s (89 % used). **At 100 % it never fired: monitoring went blind** (finding 2). After the fix: fired at 5m39s | Connections back to 4 at once; a waiting pod started within seconds |
| 5 | `latency` (800 ms) | **`LatencyBudgetFastBurn` 3m51s**, `HighLatency` 6m28s, `LatencyBudgetSlowBurn` 17m51s | Alerts cleared ~5 min after Stop (5-minute windows) |
| 6 | `bad-config` (`DATABASE_HOST` typo) | **No IncidentLens alert in 16 minutes** (finding 3). Only kube-prometheus-stack's `TargetDown` (10 min), `KubePodNotReady` (15 min), `KubeDeploymentRolloutStuck` (pending, ~25 min). After the fix: `RolloutStuck` at 5m43s | Old pod served throughout; the stuck pod was removed at once |
| + | `errors` (50 %) | **`HighErrorRate` 6m11s**, `AvailabilityBudgetFastBurn` 9m34s, `AvailabilityBudgetSlowBurn` ~20 min. Incident raised to sev1 | Alerts cleared ~5 min after Stop |

How to read it:

- **Detection speed follows the `for:` times** set in 4.1–4.5: an alert fires 1–2 minutes
  after its `for:` (metrics need a scrape and a rule evaluation first). The fastest signals
  were `ImagePullFailure` and `OOMKilled`; the slowest were `CPUThrottling` (by design: short
  bursts are normal) and the slow-burn alerts (meant for slow problems).
- **The fast-burn alerts beat the symptom alerts** for latency (3m51s vs 6m28s), but not for
  errors (9m34s vs 6m11s): at 50 % errors the 1-hour window needs ~8 minutes to cross 14.4×.
- **`MemoryNearLimit` can't warn about a fast leak:** it needs 5 minutes above 90 %, and the
  OOM kill came first, every time. It is for slow leaks; `OOMKilled` covers fast ones.
- **One replica = a tiny outage per OOM kill:** `ServiceDown` went pending for a few seconds
  while the pod restarted.

## What the drills found

1. **Wrong `service` label for sidecars, init containers and Jobs.** The container-level alerts
   took the *container* name as the service, so incidents were opened for services called
   `exporter`, `migrations` and `hog`. **Fixed:** the recording rule
   `incidentlens:pod_service:info` maps each pod to the workload that owns it; the five rules
   join on it ([alerts.md](alerts.md)).
2. **A full database blinds its own monitoring.** At 100 % of connections the exporter (a
   normal role) couldn't log in either: the connection metrics vanished, so
   `PostgresConnectionsHigh` reset just before it would have fired, and `pg_up` stayed 1, so
   `PostgresDown` didn't fire. Running apps kept working on their pooled connections, but no new
   pod could start (orders' migration step: `remaining connection slots are reserved...`).
   **Fixed:** Postgres keeps 3 connections for `pg_use_reserved_connections`, granted to the
   exporter ([database.md](database.md#database-metrics-postgres-exporter)).
3. **A rollout that can't finish raised no IncidentLens alert.** The rolling update kept the
   old pod serving (good), but nothing told us the deploy was stuck, one pod restart away
   from an outage. **Fixed:** new alert `IncidentLensRolloutStuck` (5 min) with its
   [runbook](runbooks/incidentlens-rollout-stuck.md).
4. **A stale incident swallowed new alerts.** The 2026-12-07 database incident had been reopened
   by a slow-burn alert whose "resolved" notification was lost when the cluster was shut down
   for the night (Alertmanager keeps no state). It stayed open, and the next day's bad-image
   alert was attached to it. **Fixed:** incident-manager 0.7.0 treats a firing alert not re-sent
   for 3 hours (`STALE_ALERT_HOURS`; Alertmanager re-sends every hour) as resolved when a new
   alert arrives ([incident-manager.md](incident-manager.md#alertmanager-webhook)).
5. **Argo CD's self-heal doesn't remove added fields.** It restored a changed image tag and
   `DATABASE_HOST` within seconds, but left an *added* `CHAOS_LATENCY_MS` in place while showing
   **Synced**. A hand-added setting can silently survive a "self-healing" GitOps setup.
   The runner now removes `CHAOS_*` itself ([gitops.md](gitops.md#pause-an-app-drills-incidents)).
6. **The PC went to sleep during a drill** (Modern Standby after 10 minutes): Prometheus had
   a 16-minute gap and the first latency run had to be repeated.
7. The postgres exporter was CPU-throttled 55–58 % after a cluster start (an incident, then
   under the wrong name `exporter`). Its CPU limit is now 200m.

The runner script itself had four bugs that only a real run showed (a one-item list splatted
letter by letter, `rollout status` checked before Argo CD had acted, the added-field issue
above, and a scenario without settings crashing the check); all are fixed.

### Re-run after the fixes (2026-12-08, evening)

The two drills that had found gaps were run again on the fixed version (incident-manager 0.7.0,
the new rules, `reserved_connections=3`):

| Scenario | Before the fixes | After the fixes |
|---|---|---|
| `db-connections`, filled to 100 % (85 + extra one-connection pgbench runs in the hog pod) | Exporter locked out, metrics gone, no alert | Exporter kept reporting (`pg_up` 1, 95 sessions). **`PostgresConnectionsHigh` fired at 5m39s** with `service="postgres"`, recorded 5m59s, incident auto-resolved ~1 min after Stop |
| `bad-config` | No IncidentLens alert in 16 min | **`RolloutStuck` fired at 5m43s** with `service="orders"`, recorded 6m13s |

incident-manager recorded the database alert even with every normal connection slot taken: its
pool already held open connections. The pod-to-service mapping was checked as well: every pod
maps to its workload (`postgres-0` → `postgres`, `orders-…` → `orders`).

**Back-to-back drills on one service overlap:** a slow-burn alert of the previous drill can
fire during the next one (the `cpu` report lists the `errors` drill's slow burn). `Report`
lists alerts by start time; check the alert name against the scenario.

**Still open:** setting a per-role connection limit (`ALTER ROLE orders CONNECTION LIMIT ...`)
would keep one leaking app from using the whole database; to be decided with the remediation
design in Phase 6.
