# SLOs and error budgets

This guide covers how IncidentLens measures whether each service is **reliable enough**: **SLIs** (what we measure), **SLOs** (the targets), **error budgets** (the failures we accept) and **burn-rate alerts** (warning before the budget runs out).

Rules: `deploy/helm/incidentlens-monitoring/rules/incidentlens-slo.yaml` · Tests: `tests/incidentlens-slo.test.yaml` · Dashboard: Grafana → IncidentLens → **IncidentLens: SLOs and error budgets**

## Concepts in plain English

| Term | Meaning |
|---|---|
| **SLI** (Service Level Indicator) | A number that describes what users experience, as a share of good events: "99.7 % of requests succeeded" |
| **SLO** (Service Level Objective) | The target for an SLI over a time window: "99.5 % of requests succeed, over 7 days" |
| **SLA** (Service Level Agreement) | A promise to customers with consequences (refunds). We have none; SLOs are internal and stricter than any SLA would be |
| **Error budget** | 100 % minus the SLO: the failures we *accept*. 99.5 % → 0.5 % of requests may fail. It is spent by incidents, risky deploys and experiments |
| **Burn rate** | How fast the budget is being spent, compared with the "sustainable" pace. 1 = it lasts exactly the window; 10 = it is gone in a tenth of the window |
| **Error budget policy** | What the team agreed to do when the budget is low or spent (see [below](#error-budget-policy)) |

Why not aim for 100 %? Because it is impossible and very expensive, and users can't tell 99.99 % from 100 % (their own Wi-Fi fails more often). An SLO says "this is reliable enough"; the budget turns the rest into room for change: while budget is left, ship features; when it's gone, work on reliability.

## Our SLIs and SLOs

Per service (orders, payments, inventory), over a **rolling 7 days**, counted in **requests**:

| SLI | Good request | SLO | Error budget |
|---|---|---|---|
| **Availability** | Did not fail with a server error (status 5xx) | 99.5 % | 0.5 % of requests |
| **Latency** | Answered within 0.5 seconds | 99 % | 1 % of requests |

- **Counted:** every business request (`/orders`, `/payments`, `/inventory`...). **Not counted:** `/health`, `/ready`, `/metrics` (machines, not users).
- **4xx is good.** 404 Not Found or 422 invalid input mean the *client* made a mistake; the service worked correctly.
- **Request-based, not time-based.** "99.5 % of requests", not "up 99.5 % of the time". The PC is off at night: with requests, those hours simply don't count.
- **7 days, not the usual 30.** Long enough to show a trend, short enough for this project; Prometheus keeps 8 days of data (5 GiB volume). For 30 days: `retention: 32d` (and a bigger volume), and `[7d]` → `[30d]` in the rules.
- **Measured where the request is handled** (the service's own metrics). Blind spot: if a service is completely down, requests never reach it and nothing is counted. `IncidentLensServiceDown` and `IncidentLensNoAvailablePods` ([alerts.md](alerts.md)) cover that case.
- The targets are a starting point. After a week of data, check the dashboard: a target that's never at risk is too loose; one that's always broken is too strict or the service needs work.

### Worked example

payments handles 100,000 requests in 7 days. Availability budget = 0.5 % = **500 failed requests**.

- An incident fails 200 requests: 40 % of the budget is used, **60 % remains**.
- During that incident, 10 % of requests failed. Burn rate = 10 % / 0.5 % = **20**: at that pace the whole weekly budget would be gone in 7 days / 20 = **8.4 hours**.

## How it works

```
 services ─► http_requests_total{status}, http_request_duration_seconds_bucket{le="0.5"}
                │ (Prometheus, every 30 s)
                ▼
 recording rules (pre-calculated, per service):
   failed share and slow share over 5m, 30m, 1h, 6h, 7d
   burn rate = failed share / 0.005   (latency: slow share / 0.01)
   error budget remaining = 1 - (7-day failed share / 0.005)
                │
                ├─► Grafana "SLOs and error budgets" dashboard
                └─► burn-rate alerts ─► Alertmanager ─► Discord
```

**Recording rules** compute a query in advance and store the result as a new metric (e.g. `service:slo_availability_error_budget:remaining`). Dashboards and alerts then read one small series instead of re-calculating 7 days of data every time. The names follow the Prometheus convention `level:metric:operation`.

Traffic: the local cluster has no users, so the **synthetic traffic generator** (`deploy/traffic/`, deployed by Argo CD) sends about 1 request per second, spread over the three services: reads, plus some 404 and 422 answers. Real teams run such "synthetic probes" too. Without traffic, an SLI has nothing to measure.

## Burn-rate alerts

Alerting on "5xx right now" (like `IncidentLensHighErrorRate`) catches outages, but can't tell a 1-minute blip from a slow leak that ruins the week. Burn-rate alerts ask: **at this pace, will we break the SLO?** This is the "multiwindow, multi-burn-rate" method from Google's *SRE Workbook*, chapter "Alerting on SLOs".

| Alert | Fires when | for | Severity | Meaning |
|---|---|---|---|---|
| `IncidentLensAvailabilityBudgetFastBurn` | burn rate > 14.4 over **1 h** and over the last **5 min** | 2m | critical | Serious incident: about 9 % of the weekly budget per hour. Act now |
| `IncidentLensAvailabilityBudgetSlowBurn` | burn rate > 6 over **6 h** and over the last **30 min** | 15m | warning | Ongoing degradation: about 21 % of the budget per 6 hours. Act today |
| `IncidentLensLatencyBudgetFastBurn` | same as above, for slow requests | 2m | critical | |
| `IncidentLensLatencyBudgetSlowBurn` | same as above, for slow requests | 15m | warning | |

- **Two windows per alert.** The long window (1 h / 6 h) proves the problem is real and significant; the short one (5 min / 30 min) proves it is *still happening*, so the alert clears soon after the fix instead of an hour later.
- **Minimum traffic:** each alert also needs more than 0.05 requests per second (3 per minute). Otherwise 1 failed request out of 2 would be a 50 % error rate and page someone.
- All four names start with `IncidentLens`, so they reach Discord like the other alerts ([notifications.md](notifications.md)).
- A fast burn usually also triggers the symptom alerts (`HighErrorRate`, `HighLatency`). They answer different questions: "something is wrong now" vs "this threatens our objective".

## Read the dashboard

Grafana → **Dashboards** → **IncidentLens** → **IncidentLens: SLOs and error budgets** (port-forward: [observability.md](observability.md#open-the-tools)).

| Panel | What to look for |
|---|---|
| Error budget remaining | Green above 50 %, yellow 25–50 %, orange 0–25 %, red below 0 (SLO missed) |
| SLIs over 7 days | Availability and "fast enough" share vs. 99.5 % / 99 % |
| Burn rate (1 h) | Normally near 0. The lines mark 1 (sustainable), 6 (slow-burn level) and 14.4 (fast-burn level) |
| Budget over time / Requests per second | When the budget was spent, and whether there was traffic to measure |
| Error budget alerts firing now | The burn-rate alerts that are firing |

PromQL to try on Prometheus' **Query** page:

```promql
service:slo_availability_error_budget:remaining      # 1 = 100 % left
service:slo_latency_burn_rate:1h                      # how fast the latency budget burns
1 - service:sli_availability_errors:ratio_rate7d      # 7-day availability, e.g. 0.9993
```

## Try it: starve a service of CPU

Since Milestone 4.6 payments can also return 5xx on demand (`CHAOS_ERROR_RATE`, scenario `errors` in [chaos.md](chaos.md)); a service that is completely down records nothing. A realistic failure that needs no code change is **CPU starvation**: shrink the CPU of the *running* payments pod. Requests get slower and the **latency** budget burns. It only touches the local cluster and is undone with one command.

Kubernetes (v1.35+) can **resize a running pod in place**, without restarting it. Argo CD watches the Deployment, not single pods, so no pause is needed.

```powershell
$pod = kubectl --context kind-incidentlens -n incidentlens get pod -l app.kubernetes.io/instance=payments -o jsonpath='{.items[0].metadata.name}'
@"
spec:
  containers:
    - name: payments
      resources:
        requests:
          cpu: 5m
        limits:
          cpu: 5m
"@ | Set-Content "$env:TEMP\cpu-starve.yaml"
kubectl --context kind-incidentlens -n incidentlens patch pod $pod --subresource resize --patch-file "$env:TEMP\cpu-starve.yaml"
```

- `5m` = 5 millicores, 0.5 % of one CPU core (Git says 250m). Expected: `pod/payments-... patched`, then Kubernetes events `ResizeStarted` / `ResizeCompleted` and no restart.
- Watch the SLO dashboard (payments: latency burn rate, "fast enough") and Discord. Keep the PC awake: sleep freezes the whole cluster, Prometheus included.

**Undo:** delete the pod. The Deployment creates a fresh one with Git's values (250m):

```powershell
kubectl --context kind-incidentlens -n incidentlens delete pod $pod
```

**Always undo before shutting down.** The resize belongs to that pod and survives a cluster restart; at 5m CPU, Python can't even finish starting, so payments stays down after the next boot (that happened once: `ServiceDown`, `NoAvailablePods` and `ContainerRestarting` fired until the pod was deleted).

### Measured (2026-12-05)

| Run | Effect on payments | Alerts |
|---|---|---|
| 20m CPU, ~15 min (the PC then went to sleep) | Throttled in ~22 % of CPU periods; P95 latency 0.01 s → 0.24 s, under the 0.5 s line | None: users would barely notice |
| 5m CPU, ~32 min | 10–18 % of requests slower than 0.5 s; latency burn rate (1 h) climbed to 6.8 | `IncidentLensHighLatency` fired after ~6 min (22:10–22:25). Fast burn (> 14.4) did **not** fire: most requests still finished in time |

What it taught:

- **Throttled is not the same as slow for users.** These requests need very little CPU, so even 2 % of a core answers within 0.25 s. That is why the SLO, not CPU throttling, decides whether to page.
- **Early in a window, small incidents look huge.** The 7-day window held only ~7 hours of traffic (2,435 payments requests). 1 % of that is 24 allowed slow requests; the test made 57, so the budget showed **−133 %** ("SLO missed"). With a full week of traffic (~100,000+ requests) the same 57 would be ~3–5 % of the budget. It recovered as normal traffic filled the window.
- **Burn-rate alerts are tuned for a full window.** A moderate, steady slowdown (burn rate ~7) is below the fast-burn line (14.4) and needs hours above 6 for the slow-burn alert. It is the symptom alert `IncidentLensHighLatency` that caught it.

## Error budget policy

What we agreed to do, by budget remaining (either SLO, any service):

| Budget remaining | Action |
|---|---|
| > 50 % | Normal work. Deploy freely; chaos experiments allowed |
| 25–50 % | Look at what used it (incidents, deploys). No chaos experiments on that service |
| 0–25 % | Only fixes and reliability work for that service. Every deploy needs a rollback plan |
| < 0 (SLO missed) | Feature freeze for that service until the budget is positive again; write a [postmortem](postmortems/README.md) |

This is how SLOs change decisions: the budget, not opinions, says when to slow down.

**Planned tests are the exception.** Budget spent by a deliberate test in this lab (a
[chaos drill](chaos.md) or a [load test](load-testing.md)) is written down with the test's
results, but doesn't trigger the freeze: the "incident" was the test itself. Example: the
2026-12-08 step load test took orders' latency budget to −1,470 %; it recovers when those
requests leave the 7-day window (2026-12-15). In a real company these tests would run against a
staging copy, so they wouldn't touch production's budget at all.

**Capacity** (measured in [load-testing.md](load-testing.md), 1 pod, CPU limit 250m): orders
handles ~13 requests/s within the latency SLO, payments and inventory ~50 requests/s. Overload
shows up as slowness, not errors, so the latency SLO is the one that catches it.

## Install

Everything is part of the `incidentlens-monitoring` chart and the `traffic` app, deployed by Argo CD from Git ([gitops.md](gitops.md)). The 8-day retention and the Prometheus volume are in `deploy/monitoring/kube-prometheus-stack-values.yaml` (monitoring stack, installed with Helm: [observability.md](observability.md)).

Check:

```powershell
kubectl --context kind-incidentlens -n monitoring get prometheusrule incidentlens-monitoring-slo
kubectl --context kind-incidentlens -n monitoring get pvc
kubectl --context kind-incidentlens -n incidentlens get deploy traffic-generator
```

Expected: the PrometheusRule exists; a `Bound` 5Gi volume whose name starts with `prometheus-monitoring-kube-prometheus-prometheus-db`; `traffic-generator` `1/1`. On Prometheus' **Alerts** page the groups `incidentlens.slo.*` list 26 rules, all healthy.

### Test the rules (promtool)

```powershell
docker run --rm -v "${PWD}/deploy/helm/incidentlens-monitoring:/work" -w /work/tests --entrypoint promtool prom/prometheus:v3.16.0 test rules incidentlens-slo.test.yaml
```

Expected: `SUCCESS`. The five tests cover a healthy service, errors within budget (0.25 % → half the budget, no alert), an outage (20 % errors → fast burn at 40×, slow burn after 15 min), slow requests (latency fast burn) and too little traffic (no alert). CI runs them on every pull request.

## Runbooks

- Availability burn (fast and slow): [runbooks/incidentlens-availability-budget-burn.md](runbooks/incidentlens-availability-budget-burn.md)
- Latency burn (fast and slow): [runbooks/incidentlens-latency-budget-burn.md](runbooks/incidentlens-latency-budget-burn.md)

The fast and slow alerts share a runbook: the steps are the same, only the urgency differs.

## Troubleshooting

| Problem | Cause | Fix |
|---|---|---|
| SLO panels say **No data** | No traffic yet, or the rules are not loaded | `kubectl ... -n incidentlens get deploy traffic-generator`; Prometheus → **Alerts**: are the `incidentlens.slo.*` groups listed? Wait 5 minutes after a fresh start |
| Budget shows exactly 100 % for days | Nothing failed (good), or no 5xx can happen | Expected on a healthy cluster |
| Budget jumped down after a test | The test spent real budget | Expected: the 7-day window "forgets" it after 7 days. Test against the [error budget policy](#error-budget-policy) |
| Burn rate is high but no alert | Traffic below 0.05 req/s, or the `for:` time not reached | Check `service:sli_requests:rate5m`; wait |
| A total outage didn't move the availability SLI | Requests never reached the service, so nothing was counted | Expected blind spot of server-side SLIs; `ServiceDown` / `NoAvailablePods` alert instead |
| 7-day numbers look "too good" (or a small test looks catastrophic) right after setup | The window only contains the data collected so far, so the budget (1 % of *those* requests) is small | Wait; after 7 days the window is full. See [Measured](#measured-2026-12-05) |
| payments down after a restart, CPU shows `5m` | A CPU-starvation test was not undone before shutting down | `kubectl ... -n incidentlens delete pod <payments pod>` |
| Prometheus data gone after a restart | No persistent volume (before Milestone 4.1) | `kubectl ... -n monitoring get pvc` should show the Prometheus volume `Bound` |
| `promtool test` FAILED with `4.999999E-01` vs `5E-01` | Floating-point rounding | Compare with `round(<expr>, 0.001)` as in the test file |
