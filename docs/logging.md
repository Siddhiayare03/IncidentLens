# Logging: Structured Logs with Loki and Alloy

This guide covers how IncidentLens collects every container's logs into **Loki**, how to search them in **Grafana**, and how the services write their logs.

Metrics (see [observability.md](observability.md)) tell you **that** something is wrong. Logs tell you **why**.

## Concepts in plain English

| Term | Meaning |
|---|---|
| **Log line** | One message a program writes, e.g. "Order X not found" |
| **Structured log** | A log line written as JSON with named fields (`level`, `status`, `route`...) instead of free text, so tools can filter on fields reliably |
| **stdout** | A program's normal output. Containers write logs there; Kubernetes stores them, and `kubectl logs` shows them |
| **Loki** | Stores log lines from all containers and lets you search them. Like Prometheus, but for logs |
| **Grafana Alloy** | A collector that reads every container's logs and sends them to Loki |
| **Stream** | All log lines that share the same labels, e.g. `{namespace="incidentlens", app="orders"}` |
| **Label** | An indexed tag on a stream used to *find* logs quickly (namespace, app, pod, container). Kept few on purpose |
| **LogQL** | Loki's query language. Starts with a label selector `{...}`, then filters and parsers |
| **Kubernetes event** | A record of something Kubernetes did: scheduled a pod, pulled an image, killed a container, a probe failed... |

## How it fits together

```
 namespace: incidentlens                       namespace: monitoring
 ┌────────────────────────────┐               ┌──────────────────────────────────────────────────────┐
 │ orders/payments/inventory  │  kubectl-logs │                                                      │
 │   write JSON to stdout ────┼──────style────┼─► Alloy ──► Loki (stores 2 days) ──► Grafana (search) │
 │ (every other pod too)      │  via K8s API  │     ▲                                                │
 └────────────────────────────┘               │     └── Kubernetes events (Killing, BackOff, ...)    │
                                              └──────────────────────────────────────────────────────┘
```

## How the services log

Code: `services/<service>/app/logging_config.py` and `app/middleware.py`.

With `LOG_FORMAT=json` (set by our Helm chart in Kubernetes), each line is one JSON object:

```json
{"timestamp": "2026-12-04T06:57:30.467Z", "level": "WARNING", "service": "orders", "logger": "app.access",
 "message": "GET /orders/does-not-exist 404 0.8ms", "method": "GET", "route": "/orders/{order_id}",
 "path": "/orders/does-not-exist", "status": 404, "duration_ms": 0.85}
```

- **`LOG_FORMAT=text`** is the default when you run `uvicorn` on your PC: readable lines like `2026-12-04 12:00:01 INFO [app.routes] Created order ...`.
- **One access-log line per request** (logger `app.access`) with `method`, `route`, `path`, `status` and `duration_ms`. Level: `INFO` for success, `WARNING` for 4xx (client mistakes), `ERROR` for 5xx (service failures).
- **`/health`, `/ready` and `/metrics` are not logged.** Kubernetes and Prometheus call them every few seconds; logging them buried the real lines.
- uvicorn's own access log is switched off (`--no-access-log` in the Dockerfile), because our line replaces it. uvicorn's other messages (startup, errors) go through the same JSON formatter.
- Errors with a traceback get an `exception` field holding the full traceback.
- Lines written **during a request** also get `trace_id` and `span_id`, linking them to that request's trace in Tempo. In Grafana, a **View trace** link appears next to `TraceID` in the line's details. See [tracing.md](tracing.md).
- Extra fields can be added in code with `logger.info("...", extra={"order_id": order.id})`.

See the logs of one pod directly:

```powershell
kubectl --context kind-incidentlens -n incidentlens logs deploy/orders --tail=5
```

## Files

| File | Purpose |
|---|---|
| `services/<service>/app/logging_config.py` | JSON formatter and `setup_logging()` |
| `services/<service>/app/middleware.py` | Request middleware: metrics + one access-log line per request |
| `deploy/monitoring/loki-values.yaml` | Our settings for Loki |
| `deploy/monitoring/alloy-values.yaml` | Our settings for Alloy, including the collection pipeline and its (reduced) permissions |
| `deploy/monitoring/kube-prometheus-stack-values.yaml` | Adds Loki as a Grafana data source |

## Install

Run from the `IncidentLens` folder. Prometheus/Grafana must already be installed ([observability.md](observability.md)).

### 1. Loki

```powershell
helm upgrade --install loki oci://ghcr.io/grafana-community/helm-charts/loki --version 21.6.5 -n monitoring -f deploy/monitoring/loki-values.yaml --kube-context kind-incidentlens --wait --timeout 10m
```

- The free Loki chart moved from Grafana's own repository to the community-run `grafana-community` one in March 2026. Older guides use `grafana/loki`, which is now for the paid Enterprise version.
- Our settings run Loki as **one pod** ("Monolithic" mode), store logs on that pod's disk, keep them **2 days**, and switch off caches, the gateway and test pods (they would need over 1 GB of memory).

### 2. Alloy

```powershell
helm upgrade --install alloy oci://ghcr.io/grafana/helm-charts/alloy --version 1.16.0 -n monitoring -f deploy/monitoring/alloy-values.yaml --kube-context kind-incidentlens --wait --timeout 5m
```

- Alloy reads logs **through the Kubernetes API**, the same way `kubectl logs` does, so it needs no access to the node's disk.
- Its permissions are reduced to exactly what it needs: read pods, pod logs, namespaces and events. The chart's defaults would also let it read every Secret and ConfigMap in the cluster.

### 3. Add Loki to Grafana

The data source is defined in `kube-prometheus-stack-values.yaml`, so re-run the stack install:

```powershell
helm upgrade --install monitoring oci://ghcr.io/prometheus-community/charts/kube-prometheus-stack --version 94.4.1 -n monitoring -f deploy/monitoring/kube-prometheus-stack-values.yaml --kube-context kind-incidentlens --wait --timeout 10m
```

> **Since Milestone 3.3, Argo CD deploys `incidentlens-monitoring` and the services from Git**
> ([gitops.md](gitops.md)). Don't install them with Helm: a Helm release would fight Argo CD over
> the same objects. On a new cluster, follow [rebuild.md](rebuild.md).

### Check it worked

```powershell
kubectl --context kind-incidentlens -n monitoring get pods -l "app.kubernetes.io/name in (loki,alloy)"
```

Expected:

```
NAME                    READY   STATUS    RESTARTS   AGE
alloy-ff7d9b75c-j64gp   2/2     Running   0          2m
loki-0                  2/2     Running   0          4m
```

## Search logs in Grafana

1. Send some traffic: `.\scripts\generate-traffic.ps1`
2. Open Grafana (see [observability.md](observability.md), "Open the tools").
3. **Dashboards → IncidentLens → IncidentLens: Service Overview**, scroll to the **Logs (Loki)** row:
   - **Log volume by level**: log lines per minute by level. A jump in warn/error lines is often the first sign of trouble.
   - **Warnings and errors**: the latest problem lines. Click one to see all its fields.
   - **Kubernetes events**: what Kubernetes did to the services.
4. For free-form searching: **☰ → Explore**, choose **Loki** at the top, switch the editor to **Code**, and try the queries below.

### LogQL examples

| Query | Shows |
|---|---|
| `{namespace="incidentlens"}` | Every log line from the services' namespace |
| `{app="orders"}` | Only the Orders service |
| `{app="orders"} \|= "not found"` | Orders lines containing the text "not found" |
| `{namespace="incidentlens"} \| json \| status >= 400` | Requests that failed, using the JSON `status` field |
| `{namespace="incidentlens"} \| json \| level="ERROR"` | Error lines only |
| `{namespace="incidentlens"} \| json \| duration_ms > 100` | Slow requests (over 100 ms) |
| `sum by (app) (count_over_time({namespace="incidentlens"} \| json \| status = 404 [5m]))` | Number of 404s per service in the last 5 minutes (a metric made from logs) |
| `{job="loki.source.kubernetes_events", namespace="incidentlens"}` | Kubernetes events for our services |
| `{job="loki.source.kubernetes_events"} \| json \| reason=~"BackOff\|OOMKilling\|Unhealthy"` | Events that signal trouble |
| `{namespace="monitoring", app="grafana"}` | Logs of Grafana itself (any pod's logs are collected) |

(In the table, `\|` is just `|`; it is escaped for the table format.)

How to read a query:
- `{...}` **selects streams by label**. Every query starts with one.
- `|= "text"` keeps lines containing the text; `!= "text"` drops them.
- `| json` **parses** the JSON line so its fields can be used in filters, e.g. `| status >= 400`.
- `count_over_time(...[5m])` turns log lines into numbers, so they can be graphed.

### Why `level` and `status` are not labels

Loki indexes only labels, and every distinct combination of label values creates a separate stream. Making `status` or `path` a label would create thousands of tiny streams and slow Loki down (the same "high cardinality" problem as in Prometheus). So labels are limited to `namespace`, `app`, `pod` and `container`; everything else stays in the JSON line and is read at query time with `| json`. Loki 3 also detects the level automatically and offers it as `detected_level`.

## See a Kubernetes event arrive

```powershell
kubectl --context kind-incidentlens -n incidentlens delete pod -l app.kubernetes.io/instance=payments
```

Within ~30 seconds, the **Kubernetes events** panel shows lines such as:

```
Normal Killing Pod/payments-...: Stopping container payments
Normal Scheduled Pod/payments-...: Successfully assigned incidentlens/payments-... to incidentlens-control-plane
Normal Started Pod/payments-...: Container started
```

In Phase 4, failure tests will produce warning events such as `BackOff` and `OOMKilling`, and the Phase 5 AI investigation will use these as evidence.

## Resource use

Loki and Alloy add roughly 300–400 MB. With everything installed, the kind node uses about 2.5–3.5 GB:

```powershell
docker stats --no-stream incidentlens-control-plane
```

## Uninstall

```powershell
helm uninstall alloy -n monitoring --kube-context kind-incidentlens
helm uninstall loki -n monitoring --kube-context kind-incidentlens
```

## Troubleshooting

| Problem | Cause | Fix |
|---|---|---|
| Logs panels say **No data** | No recent logs, or Alloy isn't sending | Run the traffic script; then `kubectl --context kind-incidentlens -n monitoring logs deploy/alloy -c alloy --tail=50` and look for `level=error` |
| Grafana: *Loki: Bad Gateway* / data source test fails | Loki isn't running or not ready yet | `kubectl ... -n monitoring get pod loki-0`; it can take ~1 minute after install |
| Alloy logs show `connection refused` to `loki.monitoring.svc:3100` | Loki was installed after Alloy or is restarting | Usually resolves itself; Alloy retries. Check `loki-0` is `Running` |
| Alloy logs show `forbidden` | Missing permission | Check the `rbac` section in `alloy-values.yaml`; `kubectl auth can-i list pods/log --as=system:serviceaccount:monitoring:alloy -A` should say `yes` |
| `YAML parse error on alloy/templates/rbac.yaml` | `rbac.clusterRules` set to an empty list | The chart needs at least one rule there; keep the events rule in `clusterRules` |
| Old logs disappeared | Loki keeps 2 days, and loses everything if its pod restarts (no permanent disk) | Expected locally |
| A query with `\| json` shows `__error__="JSONParserErr"` | Some lines in the stream aren't JSON (e.g. other apps' plain-text logs) | Add `\| __error__=""` after `\| json` to skip them, or narrow the selector to `{namespace="incidentlens"}` |
| Lines look like plain text instead of JSON in Kubernetes | `LOG_FORMAT` isn't `json` | Check `env.LOG_FORMAT` in `deploy/helm/incidentlens-service/values.yaml`, then `helm upgrade` the service |
