# Alerts: Prometheus rules and Alertmanager

This guide covers the IncidentLens **alert rules**: what each alert means, how they are tested, and how they are wired. What to do when one fires is in its **runbook**: [runbooks/](runbooks/README.md).

Alerts are step 1–2 of the incident lifecycle (detection and alert generation). Milestone 3.4 sends them to Discord ([notifications.md](notifications.md)); later phases build on them: Phase 4 turns each alert into an incident record, and Phase 5's AI investigation starts from one.

## Concepts in plain English

| Term | Meaning |
|---|---|
| **Alert rule** | A PromQL question Prometheus asks every 30 seconds, e.g. "is any service failing more than 5% of requests?" Every result row becomes one alert |
| **`for:`** | How long the answer must stay "yes" before the alert fires. Filters out short blips |
| **Pending / Firing / Resolved** | Pending = condition true but `for:` not over yet. Firing = sent to Alertmanager. Resolved = the condition went away |
| **Labels** | Identify the alert: `alertname`, `service`, `severity`, `pod`... Used for routing and grouping |
| **Annotations** | Human text: `summary`, `description`, `runbook`. `{{ $labels.service }}` and `{{ $value }}` are filled in |
| **Severity** | `critical` = users are affected, act now. `warning` = something is wrong or getting close, look today |
| **Alertmanager** | Receives firing alerts, **groups** related ones, **routes** them to receivers (Discord, a webhook...), and lets you **silence** them |
| **Runbook** | Step-by-step instructions for one alert: confirm, find the cause, fix safely, verify. One file per alert in [runbooks/](runbooks/README.md) |
| **MTTD** | Mean Time To Detect: how long from a problem starting until an alert fires |

## How it fits together

```
 metrics (services, kube-state-metrics, cAdvisor)
        │ scraped every 30 s
        ▼
 Prometheus ── evaluates rules/incidentlens-alerts.yaml every 30 s ──► pending ──(for: elapsed)──► firing
                                                                                                    │
                                                                                                    ▼
 Alertmanager: route alertname=~"IncidentLens.+" ──► group by alertname + service ──► receiver "incidentlens"
                                                                                       ├─► Discord (notifications.md)
                                                                                       └─► incident webhook (Phase 4)
 Grafana: "Alerts" row at the top of the Service Overview dashboard
```

## The alerts

All alerts only look at namespace `incidentlens` and carry a `service` label naming the affected service.

The four **error budget** alerts (`IncidentLens…BudgetFastBurn` / `…SlowBurn`) live in their own file, `rules/incidentlens-slo.yaml`, and are explained in [slo.md](slo.md#burn-rate-alerts).

Each alert name links to its runbook.

| Alert | Fires when | For | Severity | Chaos scenario |
|---|---|---|---|---|
| [IncidentLensServiceDown](runbooks/incidentlens-service-down.md) | Prometheus can't scrape **any** pod of a service | 2m | critical | crash, bad config |
| [IncidentLensNoAvailablePods](runbooks/incidentlens-no-available-pods.md) | A Deployment has 0 available pods | 2m | critical | bad config, crash loop |
| [IncidentLensHighErrorRate](runbooks/incidentlens-high-error-rate.md) | > 5% of requests return 5xx (with > ~3 requests/min) | 5m | critical | DB connection exhaustion |
| [IncidentLensHighLatency](runbooks/incidentlens-high-latency.md) | P95 latency > 500 ms (with > ~3 requests/min) | 5m | warning | latency injection |
| [IncidentLensImagePullFailure](runbooks/incidentlens-image-pull-failure.md) | Container **or init container** stuck in `ErrImagePull` / `ImagePullBackOff` | 2m | critical | bad container image |
| [IncidentLensRolloutStuck](runbooks/incidentlens-rollout-stuck.md) | A Deployment has more pods than wanted (old + new) and some are unavailable | 5m | warning | bad config (added in 4.6) |
| [IncidentLensContainerRestarting](runbooks/incidentlens-container-restarting.md) | More than 2 restarts in 15 minutes | – | warning | crash loop |
| [IncidentLensOOMKilled](runbooks/incidentlens-oom-killed.md) | Last exit was `OOMKilled` and it restarted in the last 10 minutes | – | warning | OOM |
| [IncidentLensMemoryNearLimit](runbooks/incidentlens-memory-near-limit.md) | Memory > 90% of the limit | 5m | warning | OOM (early warning) |
| [IncidentLensCPUThrottling](runbooks/incidentlens-cpu-throttling.md) | Throttled in > 50% of CPU periods | 10m | warning | CPU throttling |
| [IncidentLensIncidentWebhookFailing](runbooks/incidentlens-incident-webhook-failing.md) | Alertmanager can't deliver alerts to incident-manager's webhook | 5m | warning | (monitors the incident pipeline itself) |
| [IncidentLensPostgresDown](runbooks/incidentlens-postgres-down.md) | PostgreSQL doesn't answer (`pg_up == 0`), or its pod is gone (`pg_up` missing) | 1m | critical | database down |
| [IncidentLensPostgresConnectionsHigh](runbooks/incidentlens-postgres-connections-high.md) | More than 80% of `max_connections` in use | 5m | warning | DB connection exhaustion |

Design notes:

- **Symptoms first.** The first four describe what users feel (down, errors, slow). The others point at a cause inside Kubernetes, which shortens the investigation.
- **Minimum traffic.** The error and latency alerts need more than 0.05 requests/second; otherwise 1 failure out of 2 requests would be "50% errors".
- **A correct `service` label.** Kubernetes metrics (from kube-state-metrics and cAdvisor) carry `service="<the exporter>"`, which is misleading. Deployment-level rules copy the `deployment` name into `service` with `label_replace`. Pod- and container-level rules join on the recording rule **`incidentlens:pod_service:info`**, which maps each pod to the workload that owns it (`kube_pod_info`'s `created_by_name`, minus the ReplicaSet hash): `orders-74476f9789-kfflf` → `orders`, `postgres-0` → `postgres`. Until 4.6 these rules used the **container** name, which is wrong for sidecars and init containers: the chaos drills produced incidents for services called `exporter`, `migrations` and `hog`. Tested with promtool, including `postgres-0`'s exporter and a Job's pod. One such incident is still in the history: `83d2ce62` (2026-12-08 15:48 UTC, service `exporter`, "exporter is CPU-throttled"), recorded before the fix went live that evening. It was really the postgres exporter sidecar. It is left as recorded (incident history is never rewritten); the same alert today reads `service=postgres`.
- **`ErrImagePull` ↔ `ImagePullBackOff`.** Kubernetes switches between the two while retrying. The rule ignores the `reason` so the alert stays one steady series and its `for:` timer isn't restarted at every switch.
- **Init containers.** incident-manager's image is pulled first by its `migrations` init container; the app container then only waits in `PodInitializing`, which the first half of ImagePullFailure doesn't see. A second half (`or`) watches `kube_pod_init_container_status_waiting_reason` and takes the service name from the pod name (`incident-manager-767b94c466-72xqr` → `incident-manager`). Added in 4.3 after this gap was found in 4.2.
- **The database (4.5).** `IncidentLensPostgresDown` and `IncidentLensPostgresConnectionsHigh` use the metrics of the postgres-exporter sidecar ([database.md](database.md#database-metrics-postgres-exporter)), whose series carry `service="postgres"`. If the pod runs but the exporter can't be scraped, the generic `IncidentLensServiceDown` fires for `postgres`. If the **whole pod is gone**, nothing is scraped and the series simply disappear (they don't become 0), so `IncidentLensPostgresDown` also fires when `pg_up` is **absent** (`absent()`). This gap was found while preparing the 4.5 drill and is covered by a promtool test. A database outage also shows up as `HighErrorRate` on orders (it answers 503): one incident per service, so expect both.
- **Every alert also becomes an incident.** Alertmanager sends each IncidentLens alert to Discord *and* to incident-manager, which opens, correlates and resolves incidents ([incident-manager.md](incident-manager.md#alertmanager-webhook)). Each alert is classified there as an outage, degraded or risk alert; a new alert rule must be added to `ALERT_CATEGORIES` in `app/classification.py` (a test fails otherwise).
- kube-prometheus-stack also ships general alerts (`KubePodCrashLooping`, `KubeContainerWaiting`...) that can fire for the same problem later. They stay on; ours are faster, service-aware and have runbooks.
- **Two built-in alerts are switched off: the clock alerts.** `NodeClockNotSynchronising` and `NodeClockSkewDetected` fired often on this cluster: kind runs inside Docker Desktop's WSL2 virtual machine, whose clock drifts after the PC sleeps and is corrected by Windows, not by the NTP service these alerts look for. They pointed at no real problem, and alerts that fire for nothing teach people to ignore alerts. They are disabled in `deploy/monitoring/kube-prometheus-stack-values.yaml` (`defaultRules.disabled`), so they no longer show in Prometheus at all. They never reached Discord or incident-manager (built-in alerts go to `null`). On a real server with NTP they should stay on.

## Files

| File | Purpose |
|---|---|
| `deploy/helm/incidentlens-monitoring/rules/incidentlens-alerts.yaml` | The rules, in plain Prometheus format |
| `deploy/helm/incidentlens-monitoring/templates/prometheusrule.yaml` | Wraps the rules in a `PrometheusRule`; the Prometheus Operator loads it automatically |
| `deploy/helm/incidentlens-monitoring/tests/incidentlens-alerts.test.yaml` | promtool unit tests (fake data in, expected alerts out) |
| `deploy/monitoring/kube-prometheus-stack-values.yaml` | Alertmanager routing (`alertmanager.config`) |

The template reads the rules file as plain data, so Helm leaves the `{{ $labels.service }}` placeholders alone for Prometheus, and promtool can test the same file directly.

## Test the rules (promtool)

`promtool` comes inside the official Prometheus image, so nothing needs installing. From the `IncidentLens` folder (Docker Desktop running):

```powershell
docker run --rm -v "${PWD}/deploy/helm/incidentlens-monitoring:/work" -w /work/tests --entrypoint promtool prom/prometheus:v3.16.0 check rules ../rules/incidentlens-alerts.yaml
docker run --rm -v "${PWD}/deploy/helm/incidentlens-monitoring:/work" -w /work/tests --entrypoint promtool prom/prometheus:v3.16.0 test rules incidentlens-alerts.test.yaml
```

- `-v ...:/work` shares the chart folder with the container; `--entrypoint promtool` runs promtool instead of Prometheus.
- `check rules` checks the syntax and PromQL. `test rules` runs the unit tests.

Expected output:

```
Checking ../rules/incidentlens-alerts.yaml
  SUCCESS: 14 rules found

Processing test file: incidentlens-alerts.test.yaml
  SUCCESS
```

Each test feeds made-up metric values (e.g. `'1 1 0x5'`: 1, 1, then six 0s, one per minute) and checks which alerts are firing at given times, including their labels and messages, and that healthy data doesn't alert. A failing test prints the expected and the actual alerts side by side.

**Change a rule → run the tests.** CI runs them on every pull request too ([ci-cd.md](ci-cd.md)).

## Install

The rules and dashboard (`incidentlens-monitoring` chart) are deployed by **Argo CD** from Git ([gitops.md](gitops.md)): change the rules in a pull request, and after the merge Argo CD applies them. The Alertmanager routing (and the Discord receiver) is part of the monitoring stack, installed with Helm. It needs the Discord Secret to exist first ([notifications.md](notifications.md#1-create-the-discord-webhook-and-the-secret)):

```powershell
helm upgrade --install monitoring oci://ghcr.io/prometheus-community/charts/kube-prometheus-stack --version 94.4.1 -n monitoring -f deploy/monitoring/kube-prometheus-stack-values.yaml --kube-context kind-incidentlens --wait --timeout 10m
```

Prometheus and Alertmanager reload their configuration within about a minute, without restarting.

### Check it worked

```powershell
kubectl --context kind-incidentlens -n monitoring get prometheusrule incidentlens-monitoring-alerts
```

Then, with the Prometheus port-forward running ([observability.md](observability.md#open-the-tools)), open http://localhost:9090/alerts. The groups `incidentlens.availability`, `incidentlens.kubernetes`, `incidentlens.pipeline` and `incidentlens.database` list 13 alert rules, all green (**Inactive**) on a healthy cluster (the 14th rule, in `incidentlens.pods`, is the recording rule `incidentlens:pod_service:info`).

## See alerts

| Where | What you see |
|---|---|
| Grafana → Service Overview → **Alerts** row | Number of IncidentLens alerts firing now, and which ones (service, severity, pod) |
| Prometheus → http://localhost:9090/alerts | Every rule with its state: Inactive / Pending / Firing |
| Alertmanager → http://localhost:9093 | Firing alerts, grouped; silences |

## Try it: two safe live tests

Both only touch the local kind cluster and are undone in a minute.

**Since Argo CD (Milestone 3.3), pause first** (the root app, then the service's app): otherwise self-heal undoes the breakage within seconds, before any alert can fire ([gitops.md](gitops.md#pause-an-app-drills-incidents)). Resuming is also the fix.

Measured:

| Test | Alert | Time to fire (MTTD) | Resolved after the fix |
|---|---|---|---|
| Bad image tag on orders (2026-12-04, before Argo CD) | IncidentLensImagePullFailure | 3 min 15 s | ~1 min |
| Payments scaled to 0 (2026-12-04) | IncidentLensNoAvailablePods | ~3 min | ~50 s |
| Bad image tag on orders (2026-12-05, with Discord) | IncidentLensImagePullFailure | 3 min 28 s **to the Discord message** | pod repaired 3 s after resuming; ✅ in Discord ~5 min later |
| Bad image tag on orders (2026-12-06, runbook drill) | IncidentLensImagePullFailure | 2 min 41 s to fire, **3 min 11 s to the incident** | pod repaired 4 s after resuming; incident auto-resolved. [Postmortem](postmortems/2026-12-06-orders-bad-image.md) |
| Postgres scaled to 0 (2026-12-07) | IncidentLensPostgresDown (via `absent()`) | 1 min 41 s; the incident only after recovery (incident-manager needs the same database) | ready 10 s after resuming; alert resolved ~30 s later. [Details](database.md#measured-2026-12-07-orders-on-postgres-and-a-database-down-drill) |

Time to fire = up to ~1 minute until the new state shows up in the metrics (30 s scrape + 30 s rule evaluation) **plus** the 2-minute `for:`.

### Test 1: bad container image

```powershell
kubectl --context kind-incidentlens -n argocd patch application incidentlens-root --type merge --patch-file deploy/argocd/pause-sync.yaml
kubectl --context kind-incidentlens -n argocd patch application orders --type merge --patch-file deploy/argocd/pause-sync.yaml
kubectl --context kind-incidentlens -n incidentlens set image deployment/orders orders=ghcr.io/siddhiayare03/incidentlens-orders:does-not-exist
kubectl --context kind-incidentlens -n incidentlens get pods
```

A new orders pod shows `ErrImagePull` / `ImagePullBackOff`. **The old pod keeps serving**: Kubernetes only removes it once the new pod is ready (a *rolling update*), so users aren't affected, but the deployment is stuck. After ~3 minutes, `IncidentLensImagePullFailure` fires (and reaches Discord). `IncidentLensServiceDown` does **not**: the old pod still answers. Undo (resume):

```powershell
kubectl --context kind-incidentlens apply -f deploy/argocd/root-app.yaml
kubectl --context kind-incidentlens -n argocd patch application incidentlens-root --type merge --patch-file deploy/argocd/sync-now.yaml
```

The root app re-applies the orders app from Git, which turns its automated sync back on; Argo CD then sets the real image again.

### Test 2: no pods

```powershell
kubectl --context kind-incidentlens -n argocd patch application incidentlens-root --type merge --patch-file deploy/argocd/pause-sync.yaml
kubectl --context kind-incidentlens -n argocd patch application payments --type merge --patch-file deploy/argocd/pause-sync.yaml
kubectl --context kind-incidentlens -n incidentlens scale deployment payments --replicas=0
```

After ~3 minutes, `IncidentLensNoAvailablePods` fires. `IncidentLensServiceDown` does **not**: with no pod there is nothing to scrape, so payments' `up` metric disappears instead of becoming 0. That is why both alerts exist. Undo (resume):

```powershell
kubectl --context kind-incidentlens apply -f deploy/argocd/root-app.yaml
kubectl --context kind-incidentlens -n argocd patch application incidentlens-root --type merge --patch-file deploy/argocd/sync-now.yaml
```

## Silence an alert

During planned work (or a test), silence an alert so it doesn't post to Discord: Alertmanager http://localhost:9093 → **New Silence** → matcher e.g. `alertname="IncidentLensNoAvailablePods"`, `service="payments"` → duration → **Create**. The alert still shows in Prometheus; Alertmanager just doesn't send it. Silences expire by themselves.

## Runbooks

Every alert has a runbook in [docs/runbooks/](runbooks/README.md), linked from the alert's `runbook` annotation, so it appears in the Discord message. The [runbooks README](runbooks/README.md#how-to-respond-to-any-incident) also has the general incident-response steps (acknowledge, investigate, note, resolve, postmortem).

Until Milestone 4.4 the runbooks were short sections of this page; they moved so each one can grow into a full procedure without making this guide unreadable.

## Troubleshooting

| Problem | Cause | Fix |
|---|---|---|
| Rules don't appear in Prometheus → Alerts | Not reloaded yet, or the PrometheusRule is missing | Wait ~1 minute; `kubectl ... -n monitoring get prometheusrule`; re-run the install |
| A rule shows health **err** | PromQL error | The rule's `lastError` (Prometheus → Alerts, expand the rule) says why; run `promtool check rules` |
| Alert stuck in **Pending** | Its `for:` time hasn't passed, or the condition flips on and off | Wait; check the expression on the **Query** page |
| Alert fires in Prometheus but not in Alertmanager | Not sent yet (`group_wait` 30 s), or silenced | Wait 30 s; check **Silences** in Alertmanager |
| `promtool test rules` FAILED | A rule changed and a test no longer matches (or a real mistake) | Read the `exp:` / `got:` lines; fix the rule or update the test on purpose |
| `docker: invalid reference format` when running promtool | The `${PWD}` path wasn't expanded (not PowerShell?) | Run it in PowerShell from the `IncidentLens` folder |
| No Discord message | Not sent yet (`group_wait` 30 s), silenced, or Discord rejected it | [notifications.md, Troubleshooting](notifications.md#troubleshooting) |
