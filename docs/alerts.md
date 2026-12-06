# Alerts: Prometheus rules and Alertmanager

This guide covers the IncidentLens **alert rules**: what each alert means, how they are tested, and what to check first when one fires (a short **runbook** per alert).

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
| **Runbook** | Short instructions: what the alert means and what to check first |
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

The four **error budget** alerts (`IncidentLens…BudgetFastBurn` / `…SlowBurn`) live in their own file, `rules/incidentlens-slo.yaml`, and are explained, with their runbooks, in [slo.md](slo.md#burn-rate-alerts).

| Alert | Fires when | For | Severity | Chaos scenario |
|---|---|---|---|---|
| [IncidentLensServiceDown](#incidentlensservicedown) | Prometheus can't scrape **any** pod of a service | 2m | critical | crash, bad config |
| [IncidentLensNoAvailablePods](#incidentlensnoavailablepods) | A Deployment has 0 available pods | 2m | critical | bad config, crash loop |
| [IncidentLensHighErrorRate](#incidentlenshigherrorrate) | > 5% of requests return 5xx (with > ~3 requests/min) | 5m | critical | DB connection exhaustion |
| [IncidentLensHighLatency](#incidentlenshighlatency) | P95 latency > 500 ms (with > ~3 requests/min) | 5m | warning | latency injection |
| [IncidentLensImagePullFailure](#incidentlensimagepullfailure) | Container **or init container** stuck in `ErrImagePull` / `ImagePullBackOff` | 2m | critical | bad container image |
| [IncidentLensContainerRestarting](#incidentlenscontainerrestarting) | More than 2 restarts in 15 minutes | – | warning | crash loop |
| [IncidentLensOOMKilled](#incidentlensoomkilled) | Last exit was `OOMKilled` and it restarted in the last 10 minutes | – | warning | OOM |
| [IncidentLensMemoryNearLimit](#incidentlensmemorynearlimit) | Memory > 90% of the limit | 5m | warning | OOM (early warning) |
| [IncidentLensCPUThrottling](#incidentlenscputhrottling) | Throttled in > 50% of CPU periods | 10m | warning | CPU throttling |
| [IncidentLensIncidentWebhookFailing](#incidentlensincidentwebhookfailing) | Alertmanager can't deliver alerts to incident-manager's webhook | 5m | warning | (monitors the incident pipeline itself) |

Design notes:

- **Symptoms first.** The first four describe what users feel (down, errors, slow). The others point at a cause inside Kubernetes, which shortens the investigation.
- **Minimum traffic.** The error and latency alerts need more than 0.05 requests/second; otherwise 1 failure out of 2 requests would be "50% errors".
- **A correct `service` label.** Kubernetes metrics (from kube-state-metrics and cAdvisor) carry `service="<the exporter>"`, which is misleading. The rules aggregate by `container` or `deployment` and copy that name into `service` with `label_replace`.
- **`ErrImagePull` ↔ `ImagePullBackOff`.** Kubernetes switches between the two while retrying. The rule ignores the `reason` so the alert stays one steady series and its `for:` timer isn't restarted at every switch.
- **Init containers.** incident-manager's image is pulled first by its `migrations` init container; the app container then only waits in `PodInitializing`, which the first half of ImagePullFailure doesn't see. A second half (`or`) watches `kube_pod_init_container_status_waiting_reason` and takes the service name from the pod name (`incident-manager-767b94c466-72xqr` → `incident-manager`). Added in 4.3 after this gap was found in 4.2.
- **Every alert also becomes an incident.** Alertmanager sends each IncidentLens alert to Discord *and* to incident-manager, which opens, correlates and resolves incidents ([incident-manager.md](incident-manager.md#alertmanager-webhook)). Each alert is classified there as an outage, degraded or risk alert; a new alert rule must be added to `ALERT_CATEGORIES` in `app/classification.py` (a test fails otherwise).
- kube-prometheus-stack also ships general alerts (`KubePodCrashLooping`, `KubeContainerWaiting`...) that can fire for the same problem later. They stay on; ours are faster, service-aware and have runbooks.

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
  SUCCESS: 9 rules found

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

Then, with the Prometheus port-forward running ([observability.md](observability.md#open-the-tools)), open http://localhost:9090/alerts. The groups `incidentlens.availability` and `incidentlens.kubernetes` list 9 rules, all green (**Inactive**) on a healthy cluster.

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

General first steps for any alert:

```powershell
kubectl --context kind-incidentlens -n incidentlens get pods
kubectl --context kind-incidentlens -n incidentlens describe pod <pod>      # "Events" at the bottom
kubectl --context kind-incidentlens -n incidentlens logs <pod> --previous   # logs of the crashed container
```

In Grafana: the Service Overview dashboard, the **Kubernetes events** panel, and **Explore → Loki** with `{namespace="incidentlens", app="<service>"}`.

### IncidentLensServiceDown
- **Means:** Prometheus can't read `/metrics` from **any** pod of the service: the service is not answering at all. (One failing pod next to a working one doesn't trigger it; see ImagePullFailure / ContainerRestarting.)
- **Likely causes:** the process hangs or crashed, the pod is restarting, a bad configuration change.
- **Check:** `get pods` (Running? restarts?), `logs <pod>`, and whether `/health` answers: `kubectl --context kind-incidentlens -n incidentlens port-forward svc/<service> 8001:<port>` then `Invoke-RestMethod http://localhost:8001/health`.

### IncidentLensNoAvailablePods
- **Means:** the Deployment has no ready pod: every request to the service fails.
- **Likely causes:** scaled to 0, every pod crash-looping, readiness probe failing, image can't be pulled.
- **Check:** `kubectl ... get deploy <service>` (READY 0/N?), then `describe pod` for the reason. If it was scaled to 0 on purpose, silence the alert.

### IncidentLensHighErrorRate
- **Means:** more than 5% of requests end with HTTP 5xx (the service's own fault).
- **Likely causes:** a dependency failing (e.g. the database, from Phase 4), a bug in a new version, resources running out.
- **Check:** dashboard **Responses by status code** (which route?), Loki `{namespace="incidentlens", app="<service>"} | json | level="ERROR"` (look at `exception`), Tempo `{ resource.service.name = "<service>" && span.http.status_code >= 500 }`. Was there a recent deployment? `git log --oneline -5 -- deploy/helm/values` and Argo CD's app history ([gitops.md](gitops.md#see-what-is-deployed-and-why)).

### IncidentLensHighLatency
- **Means:** the slowest 5% of requests take more than 500 ms.
- **Likely causes:** CPU throttling, a slow dependency, too much load, injected latency (chaos test).
- **Check:** dashboard **P95 / P99 latency** and **CPU throttling** panels; Tempo `{ resource.service.name = "<service>" && duration > 500ms }` and open a slow trace to see which step took the time.

### IncidentLensImagePullFailure
- **Means:** Kubernetes can't get the container image, so the new pod never starts.
- **Likely causes:** wrong image tag in the values file, image not loaded into kind (`kind load docker-image ...`), typo in the image name.
- **Check:** `describe pod <pod>` (the event says which image failed), and whether the tag exists: `docker manifest inspect ghcr.io/siddhiayare03/incidentlens-<service>:<tag>`. Fix the tag in Git, or revert the deploy commit ([gitops.md](gitops.md#roll-back)). If the alert's `container` is `migrations`, it's the init container: the pod shows `Init:ImagePullBackOff`.
- **New package on GHCR?** A first push creates a private package; the cluster can't pull it until it is made public.

### IncidentLensContainerRestarting
- **Means:** the container keeps exiting and Kubernetes keeps restarting it (often `CrashLoopBackOff`).
- **Likely causes:** invalid configuration (the service stops at startup with a validation error), failing liveness probe, out of memory.
- **Check:** `logs <pod> --previous` (why the last run stopped), `describe pod` (Last State: reason and exit code).

### IncidentLensOOMKilled
- **Means:** the container used more memory than its limit and was killed (exit code 137).
- **Likely causes:** a memory leak, a spike in work, a limit that is too low (`resources.limits.memory` in the chart, 128Mi).
- **Check:** dashboard **Memory used vs limit**; `describe pod` shows `Last State: Terminated, Reason: OOMKilled`. Raise the limit only if normal use really needs it.

### IncidentLensMemoryNearLimit
- **Means:** memory has been above 90% of the limit for 5 minutes; an OOMKill may be coming.
- **Check:** is memory growing steadily (leak) or flat (limit too tight)? Dashboard **Memory used vs limit** over a longer time range.

### IncidentLensCPUThrottling
- **Means:** the container wanted more CPU than its limit (250m) in more than half of the time periods, for 10 minutes. Requests get slower.
- **Likely causes:** more load, an expensive code path, a CPU limit that is too low.
- **Check:** dashboard **CPU throttling** and **P95 latency** (is it hurting users?), **Request rate** (more traffic?).
- **Normal after a deploy:** a starting Python service briefly needs more CPU than its limit (loading FastAPI and OpenTelemetry), so this alert (and the chart's own `CPUThrottlingHigh`, severity info) can show as **Pending** for a minute or two after pods restart. The 10-minute `for:` keeps it from firing; it only fires if throttling continues.

### IncidentLensIncidentWebhookFailing
- **Means:** Alertmanager tried to send alerts to incident-manager (`POST /webhooks/alertmanager`) and failed even after retrying. Alerts still reach Discord, but **incidents are not being recorded**, so MTTR and history will have gaps.
- **Likely causes:** incident-manager is down or not ready (its database is down); the token in the two `incident-manager-webhook` Secrets differs (the service answers 401); a wrong URL after a config change.
- **Check:** `kubectl -n incidentlens get pods -l app.kubernetes.io/name=incident-manager`; its log (`Rejected webhook call` means a token mismatch); Alertmanager's log: `kubectl -n monitoring logs alertmanager-monitoring-kube-prometheus-alertmanager-0 -c alertmanager | Select-String webhook`. See [incident-manager.md](incident-manager.md#troubleshooting).
- **After fixing:** alerts that fired meanwhile are delivered again on Alertmanager's next repeat (within 1 hour) if still firing. Ones that ended in between are lost: open those incidents by hand if they matter.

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
