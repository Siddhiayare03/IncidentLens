# Tracing: OpenTelemetry, Alloy and Tempo

This guide covers how IncidentLens records **traces** with **OpenTelemetry**, collects them with **Alloy**, stores them in **Tempo**, and links them with logs in **Grafana**.

| Signal | Answers | Stored in | Guide |
|---|---|---|---|
| Metrics | *Is* something wrong? (error rate, latency) | Prometheus | [observability.md](observability.md) |
| Logs | *What* happened? | Loki | [logging.md](logging.md) |
| **Traces** | ***Where* did the time go in this one request?** | **Tempo** | this page |

## Concepts in plain English

| Term | Meaning |
|---|---|
| **Span** | One timed step: a name, a start and end time, and details called **attributes** (e.g. `http.route`, `order.quantity`) |
| **Trace** | All the spans of one request, linked by the same **trace_id** |
| **Parent / child span** | A span started inside another one is its child. The request span is the parent of the business step inside it |
| **OpenTelemetry (OTel)** | The industry-standard, vendor-neutral way for code to produce traces (and metrics and logs). The same code works with any tracing backend |
| **OTLP** | The OpenTelemetry protocol used to send telemetry. Ports **4317** (gRPC) and **4318** (HTTP) |
| **Instrumentation** | Code that creates spans. *Automatic* instrumentation (a library) creates request spans; *manual* spans are written by hand |
| **Collector** | A program between the apps and the storage that receives, batches and forwards telemetry. Here: **Alloy** |
| **Tempo** | Grafana's trace store |
| **TraceQL** | Tempo's query language, e.g. `{ span.http.status_code >= 400 }` |
| **Sampling** | Deciding which traces to keep. We keep **100%** (fine at this volume; busy systems keep a sample) |

## What a trace looks like

```
Trace ee1a8c0bfa43ea574b5b490525f6ca7e                         total 5.0 ms
└── POST /payments                 (server span, automatic)    5.0 ms   http.route=/payments  http.status_code=201
    └── payments.process           (custom span, manual)       0.4 ms   payment.currency=USD  payment.amount=49.99
```

- The **server span** is created automatically for every request (except `/health`, `/ready` and `/metrics`, which are skipped like everywhere else).
- Each service adds **one custom span** around its business step: `orders.create`, `payments.process` or `inventory.update_stock`, with useful attributes.
- Every JSON log line written during the request carries the same `trace_id` (and the `span_id` of the step that wrote it).

> **Limitation:** the three services don't call each other yet, so each trace covers one service. Calls between services (e.g. Orders checking stock in Inventory) would produce traces spanning several services; that is planned for Phase 4.

## How it fits together

```
 namespace: incidentlens                            namespace: monitoring
 ┌───────────────────────────┐   OTLP/HTTP :4318   ┌──────────────────────────────────────────────────────┐
 │ orders/payments/inventory ├─────────────────────┼─► Alloy (batch) ──OTLP/gRPC :4317──► Tempo (2 days)  │
 │  app/tracing.py           │                     │                                          │            │
 │  JSON logs with trace_id ─┼── (logs pipeline) ──┼─► Alloy ──────────────────────────► Loki │            │
 └───────────────────────────┘                     │                                  ▲       ▼            │
                                                   │              Grafana: trace ◄────┴─── logs links      │
                                                   └──────────────────────────────────────────────────────┘
```

Why the services send to **Alloy** instead of straight to Tempo: this *collector pattern* means the services only know "send to the collector". The storage behind it can change (or be moved to a cloud service) without touching application code.

## The code

`services/<service>/app/tracing.py`:

- **`instrument_app(app)`** uses `opentelemetry-instrumentation-fastapi` to create a server span per request. It skips probe/metrics URLs and the tiny internal "send/receive" spans.
- **`configure_tracing(settings)`**: when `TRACING_ENABLED=true`, it sets up a tracer provider that:
  - labels every span with `service.name`, `service.version` and `service.namespace=incidentlens`;
  - batches finished spans and sends them in the background (requests never wait for it) using the OTLP exporter, which reads the destination from the standard `OTEL_EXPORTER_OTLP_ENDPOINT` variable.
- When tracing is **disabled** (the default on your PC), spans are cheap "no-op" objects and nothing is sent anywhere, so there are no "can't connect" errors.

A custom span in `app/routes.py`:

```python
tracer = trace.get_tracer(__name__)

with tracer.start_as_current_span("orders.create") as span:
    span.set_attribute("order.quantity", order_in.quantity)
    order = store.add(order_in)
```

`app/logging_config.py` reads the span that is active while a line is logged and adds its `trace_id` and `span_id` to the JSON.

Packages (pinned in each `requirements.txt`): `opentelemetry-sdk` and `opentelemetry-exporter-otlp-proto-http` 1.45.3, `opentelemetry-instrumentation-fastapi` 0.66b3. The "b" (beta) is normal for OpenTelemetry's instrumentation packages; this is their regular release line.

## Configuration

| Variable | Default (PC) | In Kubernetes | Meaning |
|---|---|---|---|
| `TRACING_ENABLED` | `false` | `true` | Send traces at all |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | (not set) | `http://alloy.monitoring.svc:4318` | Where to send them (standard OpenTelemetry variable) |

Both are set in `deploy/helm/incidentlens-service/values.yaml`.

To try tracing locally (optional), you would need something listening on port 4318, for example a port-forward to Alloy: `kubectl --context kind-incidentlens -n monitoring port-forward svc/alloy 4318:4318`, then run the service with `TRACING_ENABLED=true` and `OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318`.

## Files

| File | Purpose |
|---|---|
| `services/<service>/app/tracing.py` | OpenTelemetry setup |
| `services/<service>/app/routes.py` | One custom span per service |
| `services/<service>/app/logging_config.py` | Adds `trace_id` / `span_id` to log lines |
| `services/<service>/tests/test_tracing.py` | Tests with an in-memory span collector |
| `deploy/monitoring/tempo-values.yaml` | Our settings for Tempo |
| `deploy/monitoring/alloy-values.yaml` | Alloy: trace receiver (ports 4317/4318), batching, export to Tempo |
| `deploy/monitoring/kube-prometheus-stack-values.yaml` | Tempo data source and the log ↔ trace links in Grafana |

## Install

Run from the `IncidentLens` folder. Prometheus, Grafana, Loki and Alloy must already be installed ([observability.md](observability.md), [logging.md](logging.md)).

### 1. Tempo

```powershell
helm upgrade --install tempo oci://ghcr.io/grafana-community/helm-charts/tempo --version 3.2.1 -n monitoring -f deploy/monitoring/tempo-values.yaml --kube-context kind-incidentlens --wait --timeout 8m
```

- Like Loki, the Tempo chart moved to the community-run `grafana-community` repository; the old `grafana/tempo` chart is stuck on Tempo 2.9.
- Our settings: one pod, traces on the pod's own disk, kept **2 days**, only OTLP receivers, small memory limits.

### 2. Alloy (adds the trace pipeline)

```powershell
helm upgrade --install alloy oci://ghcr.io/grafana/helm-charts/alloy --version 1.16.0 -n monitoring -f deploy/monitoring/alloy-values.yaml --kube-context kind-incidentlens --wait --timeout 5m
```

### 3. Grafana data source and links

```powershell
helm upgrade --install monitoring oci://ghcr.io/prometheus-community/charts/kube-prometheus-stack --version 94.4.1 -n monitoring -f deploy/monitoring/kube-prometheus-stack-values.yaml --kube-context kind-incidentlens --wait --timeout 10m
helm upgrade --install incidentlens-monitoring deploy/helm/incidentlens-monitoring -n monitoring --kube-context kind-incidentlens --wait
```

### 4. Services (version 0.5.0, tracing on)

```powershell
foreach ($s in 'orders','payments','inventory') { docker build -t "incidentlens-${s}:0.5.0" "services\$s" }
kind load docker-image incidentlens-orders:0.5.0 incidentlens-payments:0.5.0 incidentlens-inventory:0.5.0 --name incidentlens
foreach ($s in 'orders','payments','inventory') { helm upgrade --install $s deploy/helm/incidentlens-service -f "deploy/helm/values/$s.yaml" -n incidentlens --kube-context kind-incidentlens --wait }
```

### Check it worked

```powershell
kubectl --context kind-incidentlens -n incidentlens logs deploy/orders | Select-Object -First 1
```

Expected: `{"timestamp": "...", "level": "INFO", "service": "orders", "logger": "app.tracing", "message": "Tracing enabled: exporting spans over OTLP"}`

```powershell
kubectl --context kind-incidentlens -n monitoring get pod tempo-0
```

Expected: `tempo-0   1/1   Running`.

## Explore traces in Grafana

1. Send traffic: `.\scripts\generate-traffic.ps1`, then wait ~30 seconds.
2. Open Grafana (port-forward, see [observability.md](observability.md)) → **IncidentLens: Service Overview**, scroll to **Traces (Tempo)**:
   - **Recent traces**: the latest requests. Click a trace ID to open the trace view.
   - **Failed requests**: traces that ended with HTTP 4xx/5xx.
3. In the trace view, click a span to see its attributes. Use **Logs for this span** to jump to its Loki log lines.
4. The other way round: in a Loki log line (e.g. the dashboard's **Warnings and errors** panel, or **Explore → Loki**), open the line's details and click **View trace** next to `TraceID`.
5. For your own searches: **☰ → Explore → Tempo**, choose **TraceQL** and try the queries below.

### TraceQL examples

| Query | Finds |
|---|---|
| `{ resource.service.name = "orders" }` | Traces from the Orders service |
| `{ span.http.status_code >= 400 }` | Requests that failed (4xx/5xx) |
| `{ span.http.route = "/orders/{order_id}" }` | Requests to one route |
| `{ name = "payments.process" }` | Traces that contain the custom payment span |
| `{ span.payment.currency = "EUR" }` | Payments in euros (a custom attribute) |
| `{ resource.service.namespace = "incidentlens" && duration > 10ms }` | Requests slower than 10 ms |

- `resource.` attributes describe the *service* (name, version); `span.` attributes describe one *step*.
- The automatic request spans use the classic OpenTelemetry attribute names (`http.status_code`, `http.method`, `http.route`), not the newer `http.response.status_code` style.

## Resource use

Tempo adds about 150–250 MB. With everything installed the kind node uses about 2.8 GB.

## Uninstall

```powershell
helm uninstall tempo -n monitoring --kube-context kind-incidentlens
```

Then set `TRACING_ENABLED: "false"` in `deploy/helm/incidentlens-service/values.yaml` and upgrade the services, so they stop sending.

## Troubleshooting

| Problem | Cause | Fix |
|---|---|---|
| No traces in Grafana | Tracing off, or no recent traffic | First log line of a service should say `Tracing enabled`; run the traffic script and wait ~30 s |
| Service logs show `Failed to export span batch` / `Connection refused` | Alloy isn't reachable on 4318 | `kubectl ... -n monitoring get svc alloy` should list `4317/TCP,4318/TCP`; re-run the Alloy install |
| Alloy logs show errors for `otelcol.exporter.otlp.tempo` | Tempo is down or starting | `kubectl ... -n monitoring get pod tempo-0`; Alloy retries automatically |
| How many spans got through? | — | `kubectl ... -n monitoring port-forward svc/alloy 12345:12345`, then open http://localhost:12345/metrics and compare `otelcol_receiver_accepted_spans_total` with `otelcol_exporter_sent_spans_total` |
| A TraceQL query returns nothing although traces exist | Wrong attribute name or scope | In **Explore → Tempo → Search**, the tag dropdowns list the real attribute names; e.g. it is `span.http.status_code`, not `span.http.response.status_code` |
| **View trace** link missing on log lines | The line has no `trace_id` (e.g. startup lines are outside any request) | Expected for lines not written during a request |
| Traces disappeared | Tempo keeps 2 days and loses everything if its pod restarts (no permanent disk) | Expected locally |
| Tempo logs `no jobs found` / `metrics-generator is not configured` | Idle background worker; optional feature not enabled | Harmless |
