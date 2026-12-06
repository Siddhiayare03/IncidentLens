# Observability: Metrics, Dashboards and Alerts

This guide covers how IncidentLens measures the health of its services with **Prometheus**, shows it in **Grafana**, and routes alerts through **Alertmanager**. Everything runs on the local kind cluster.

Logs are covered in [logging.md](logging.md), traces in [tracing.md](tracing.md), and IncidentLens' alert rules in [alerts.md](alerts.md).

## Concepts in plain English

| Term | Meaning |
|---|---|
| **Metric** | A number that is tracked over time, e.g. "total requests handled" |
| **Scrape** | Prometheus fetching a service's `/metrics` page. It happens every 30 seconds |
| **Time series** | One metric with one set of labels, e.g. `http_requests_total{service="orders", status="404"}` |
| **Label** | A name=value tag on a metric that lets you filter and group (`service`, `route`, `status`...) |
| **Counter** | A number that only goes up (total requests). You usually look at its *rate* (per second) |
| **Gauge** | A number that goes up and down (current stock level) |
| **Histogram** | Counts observations in buckets (e.g. "under 10 ms", "under 25 ms"...), so percentiles like P95 can be calculated |
| **P95 / P99 latency** | 95% / 99% of requests were faster than this. Shows slow requests that an average hides |
| **PromQL** | Prometheus' query language |
| **ServiceMonitor** | A Kubernetes object that tells Prometheus "scrape this Service, on this port and path" |
| **Alert rule** | A PromQL condition that, when true for long enough, creates an alert |
| **Alertmanager** | Receives alerts, groups them and sends them on (to Discord: [notifications.md](notifications.md)) |

## How it fits together

```
 ┌──────────── namespace: incidentlens ────────────┐      ┌─────────────── namespace: monitoring ───────────────┐
 │ orders    GET /metrics  ◄──┐                    │      │                                                       │
 │ payments  GET /metrics  ◄──┼── scrape every 30s ┼──────┤ Prometheus ──► stores time series ──► Grafana (dashboards)
 │ inventory GET /metrics  ◄──┘                    │      │     │                                                 │
 │ ServiceMonitors (one per service)               │      │     └── alert rules ──► Alertmanager ──► Discord        
 └─────────────────────────────────────────────────┘      │ kube-state-metrics, node-exporter: Kubernetes & node metrics
                                                          └───────────────────────────────────────────────────────┘
```

## What each service measures

Code: `services/<service>/app/metrics.py` (definitions) and `app/middleware.py` (recording).

| Metric | Type | Labels | Used for |
|---|---|---|---|
| `http_requests_total` | Counter | `method`, `route`, `status` | Request rate, error rate |
| `http_request_duration_seconds` | Histogram | `method`, `route` | P95 / P99 latency |
| `orders_created_total` | Counter | none | Orders: successful orders |
| `payments_total` | Counter | `currency` | Payments: successful payments |
| `inventory_stock_level` | Gauge | `item_id` | Inventory: current stock |

Design decisions:
- **`route` is the route pattern**, e.g. `/orders/{order_id}`, never the real path. Every distinct label value creates a new time series; one per order ID would grow forever and eventually exhaust Prometheus' memory (**high cardinality**).
- **`/health`, `/ready` and `/metrics` are not counted.** Kubernetes and Prometheus call them every few seconds; counting them would drown out real traffic and make the success rate look better than it is.
- **Unhandled exceptions are counted as `500`** before the error is passed on.
- Unknown paths are labelled `route="unmatched"`.

See the raw numbers yourself:

```powershell
kubectl --context kind-incidentlens -n incidentlens port-forward svc/orders 8001:8001
# in another terminal:
(Invoke-WebRequest http://localhost:8001/metrics -UseBasicParsing).Content
```

## Files

| File | Purpose |
|---|---|
| `services/<service>/app/metrics.py` | Metric definitions |
| `services/<service>/app/middleware.py` | Request middleware that records the metrics (and writes the access log) |
| `deploy/helm/incidentlens-service/templates/servicemonitor.yaml` | Tells Prometheus to scrape each service |
| `deploy/monitoring/kube-prometheus-stack-values.yaml` | Our settings for the monitoring stack |
| `deploy/helm/incidentlens-monitoring/` | Chart that ships our Grafana dashboards and alert rules ([alerts.md](alerts.md)) |
| `deploy/helm/incidentlens-monitoring/dashboards/service-overview.json` | The "IncidentLens: Service Overview" dashboard |
| `deploy/helm/incidentlens-monitoring/dashboards/slo-overview.json` | The "IncidentLens: SLOs and error budgets" dashboard ([slo.md](slo.md)) |
| `deploy/traffic/traffic-generator.yaml` | A small pod that keeps sending synthetic traffic (deployed by Argo CD) |
| `scripts/generate-traffic.ps1` | Sends test traffic so the dashboards have data |

## Install the monitoring stack

Run these from the `IncidentLens` folder. The local cluster must exist (see [kubernetes.md](kubernetes.md)).

### 1. Create the namespace and the Grafana admin password

```powershell
kubectl --context kind-incidentlens create namespace monitoring
$bytes = New-Object byte[] 18; [System.Security.Cryptography.RandomNumberGenerator]::Fill($bytes)
$pw = [Convert]::ToBase64String($bytes) -replace '[+/=]', 'x'
kubectl --context kind-incidentlens -n monitoring create secret generic grafana-admin --from-literal=admin-user=admin --from-literal=admin-password=$pw
Remove-Variable pw
```

- The second and third lines generate a random 24-character password.
- `create secret generic` stores it in a Kubernetes **Secret** inside the cluster. It is never written to a file, so it can't be committed to Git by accident.
- Expected output: `namespace/monitoring created` and `secret/grafana-admin created`.

> Why not the chart's default password? Many guides use `prom-operator`. Because it is published on the internet, anyone who can reach your Grafana could log in.

### 2. Install kube-prometheus-stack

**First create the Discord webhook Secret** ([notifications.md, step 1](notifications.md#1-create-the-discord-webhook-and-the-secret)): Alertmanager mounts it, and without it the Alertmanager pod waits in `ContainerCreating`.

```powershell
helm upgrade --install monitoring oci://ghcr.io/prometheus-community/charts/kube-prometheus-stack --version 94.4.1 -n monitoring -f deploy/monitoring/kube-prometheus-stack-values.yaml --kube-context kind-incidentlens --wait --timeout 10m
```

- `oci://...`: Helm downloads the chart directly from the GitHub container registry. There's no `helm repo add` needed.
- `--version 94.4.1`: pin the exact chart version so every install is identical.
- The first install downloads several images and takes 3–5 minutes.

Check the pods (all should be `Running`):

```powershell
kubectl --context kind-incidentlens -n monitoring get pods
```

```
NAME                                                     READY   STATUS
alertmanager-monitoring-kube-prometheus-alertmanager-0   2/2     Running
monitoring-grafana-...                                   3/3     Running
monitoring-kube-prometheus-operator-...                  1/1     Running
monitoring-kube-state-metrics-...                        1/1     Running
monitoring-prometheus-node-exporter-...                  1/1     Running
prometheus-monitoring-kube-prometheus-prometheus-0       2/2     Running
```

What our settings file changes (all explained in comments inside it):
- Turns off scraping of etcd, the scheduler, the controller manager and kube-proxy. kind hides them, so they would only cause permanent false alarms.
- Makes Prometheus pick up ServiceMonitors from **every** namespace (ours live in `incidentlens`).
- Keeps 8 days of data (capped at 4 GB) on a 5 GiB persistent volume, so the 7-day SLO window fits and the data survives a Prometheus restart ([slo.md](slo.md)).
- Small CPU/memory requests to fit on a laptop. The whole cluster uses about 3 GB.

### 3. Dashboards, alert rules and services

These are deployed by **Argo CD** from Git ([gitops.md](gitops.md#install-once-per-cluster)): the `incidentlens-monitoring` chart (dashboards, alert rules) and the three services. Install the stack above **first**: the charts create ServiceMonitor and PrometheusRule resources, which only exist once it is installed.

## Generate some traffic

```powershell
.\scripts\generate-traffic.ps1
```

Expected output (numbers vary):

```
Sending 300 requests...
  50 / 300
  ...
Done. Responses by status code:
  200: 140
  201: 110
  404: 35
  422: 15
```

About 15% of requests are deliberately bad (404 Not Found, 422 Validation Error), so the error panels show something. Use `-Requests 1000 -DelayMs 50` for more traffic.

> If PowerShell says *running scripts is disabled*, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once.

## Open the tools

Each tool needs its own port-forward in its own terminal:

| Tool | Port-forward command | Then open |
|---|---|---|
| Grafana | `kubectl --context kind-incidentlens -n monitoring port-forward svc/monitoring-grafana 3000:80` | http://localhost:3000 |
| Prometheus | `kubectl --context kind-incidentlens -n monitoring port-forward svc/monitoring-kube-prometheus-prometheus 9090:9090` | http://localhost:9090 |
| Alertmanager | `kubectl --context kind-incidentlens -n monitoring port-forward svc/monitoring-kube-prometheus-alertmanager 9093:9093` | http://localhost:9093 |

### Grafana login

The username is `admin`. Get the password with:

```powershell
$s = kubectl --context kind-incidentlens -n monitoring get secret grafana-admin -o jsonpath='{.data.admin-password}'
[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($s))
```

Kubernetes stores Secret values Base64-encoded (an encoding, **not** encryption). The second line decodes it.

Then go to **Dashboards → IncidentLens → IncidentLens: Service Overview**.

### What the dashboard shows

| Panel | Question it answers |
|---|---|
| Request rate | How busy is each service? |
| Server error rate (5xx) | What % of requests fail because of *the service*? Shows **0** while all is well; that is the goal |
| Responses by status code | Breakdown by HTTP status: 4xx = client mistakes, 5xx = service failures |
| P95 / P99 latency | How slow are the slowest 5% / 1% of requests? |
| Container restarts | Did anything crash or get restarted? |
| Memory used vs limit | How close is each container to being OOMKilled? |
| CPU throttling | Is the container being slowed down by its CPU limit? |
| Alerts row (top) | How many IncidentLens alerts are firing, and which ([alerts.md](alerts.md)) |
| Orders / Payments / Stock | Business activity |
| Logs (Loki) row | Log volume by level, latest warnings/errors, Kubernetes events ([logging.md](logging.md)) |
| Traces (Tempo) row | Recent traces and failed requests ([tracing.md](tracing.md)) |

The kube-prometheus-stack also installs ready-made dashboards for Kubernetes itself (e.g. *Kubernetes / Compute Resources / Namespace (Pods)*).

### Prometheus: check scraping and try queries

On http://localhost:9090 → **Status → Targets** (on some versions: **Status → Target health**), the `incidentlens/orders`, `payments` and `inventory` targets should be **UP**.

Try these in the **Query** page:

| PromQL | Meaning |
|---|---|
| `up{namespace="incidentlens"}` | 1 = Prometheus can scrape the service, 0 = it can't |
| `sum by (service) (rate(http_requests_total[5m]))` | Requests per second, per service, averaged over 5 minutes |
| `sum by (service, status) (increase(http_requests_total[15m]))` | Number of requests per status code in the last 15 minutes |
| `histogram_quantile(0.95, sum by (service, le) (rate(http_request_duration_seconds_bucket[5m])))` | P95 latency per service, in seconds |
| `inventory_stock_level` | Current stock per item |

- `rate(x[5m])`: per-second increase of a counter, averaged over 5 minutes.
- `sum by (service)`: add up all series, keeping one result per service.
- `le` ("less than or equal") is the histogram bucket label that `histogram_quantile` needs.

### Alertmanager

On http://localhost:9093 you'll see one alert: **Watchdog**. It is *meant* to always fire: it proves the whole alert pipeline works. If Watchdog ever disappears, alerting itself is broken. IncidentLens' own alerts appear here too when they fire; see [alerts.md](alerts.md).

The stack also ships many standard Kubernetes alert rules (e.g. a pod crash-looping). Thanks to our settings, none of them fire on a healthy kind cluster.

## Changing the dashboard

The dashboard is stored in Git as `deploy/helm/incidentlens-monitoring/dashboards/service-overview.json`. Edits made in the Grafana UI are **not saved** back to it. To change it:

1. Edit it in Grafana, then **Export → Export as JSON** (on some versions: **Share → Export**) and save it over the JSON file.
2. Commit it in a pull request. After the merge, Argo CD deploys it and Grafana reloads the dashboard.

Any `*.json` file added to that `dashboards/` folder becomes another dashboard.

## Resource use

With the services and the full monitoring stack, the kind node uses about **3 GB** of memory. Check it with:

```powershell
docker stats --no-stream incidentlens-control-plane
```

## Uninstall the monitoring stack

```powershell
helm uninstall incidentlens-monitoring -n monitoring --kube-context kind-incidentlens
helm uninstall monitoring -n monitoring --kube-context kind-incidentlens
```

Then deploy the services with `--set metrics.enabled=false`, because without the stack the ServiceMonitor type doesn't exist.

## Troubleshooting

| Problem | Cause | Fix |
|---|---|---|
| `no matches for kind "ServiceMonitor"` when installing a service | The monitoring stack isn't installed, so Kubernetes doesn't know what a ServiceMonitor is | Install the stack first, or add `--set metrics.enabled=false` |
| `secret "grafana-admin" not found` / Grafana pod stuck in `CreateContainerConfigError` | Step 1 was skipped | Create the Secret (step 1); the pod recovers by itself |
| Grafana says "Invalid username or password" | Wrong password | Read it again with the command under **Grafana login** |
| A service target is **DOWN** in Prometheus | The pod isn't running, or `/metrics` fails | `kubectl ... -n incidentlens get pods`; open `/metrics` through port-forward |
| Target missing completely | No ServiceMonitor, or Prometheus isn't selecting it | `kubectl --context kind-incidentlens -n incidentlens get servicemonitors`; check `serviceMonitorSelectorNilUsesHelmValues: false` in our settings file |
| Dashboard panels say **No data** | No traffic in the selected time range | Check the traffic generator (`kubectl ... -n incidentlens get deploy traffic-generator`) or run `.\scripts\generate-traffic.ps1`; wait 30–60 s and check the time range (top right) |
| "Server error rate (5xx)" is empty | There are no 5xx errors; there's nothing to divide | Expected while the services are healthy |
| Dashboard missing in Grafana | The ConfigMap isn't there or has the wrong label | `kubectl --context kind-incidentlens -n monitoring get configmap -l grafana_dashboard=1` |
| Pods `Pending` or the PC gets very slow | Not enough memory for Docker | Docker Desktop → **Settings → Resources**: give it more memory, or stop other containers |
| `Error: INSTALLATION FAILED: ... context deadline exceeded` | Image downloads took longer than `--timeout` | Run the same command again; downloaded images are reused |
