# Runbook: latency error budget burn

For two alerts, from `incidentlens.slo.alerts` in `deploy/helm/incidentlens-monitoring/rules/incidentlens-slo.yaml`:

| Alert | Severity | Fires when | Urgency |
|---|---|---|---|
| **IncidentLensLatencyBudgetFastBurn** | critical | burn rate > 14.4 over 1 h and the last 5 min, for 2 min | **Act now**: ~9% of the weekly budget per hour |
| **IncidentLensLatencyBudgetSlowBurn** | warning | burn rate > 6 over 6 h and the last 30 min, for 15 min | **Act today**: ~21% of the budget per 6 hours |

First: acknowledge the incident ([README, step 2](README.md#how-to-respond-to-any-incident)).

## Meaning

The latency SLO is **99% of requests answered within 0.5 s over 7 days**. The error budget is the 1% allowed to be slower. A high burn rate means too many requests are slow ([slo.md](../slo.md)).

## Impact

Users wait. The requests succeed, but slowly.

## Triage

1. **Budget and burn:** Grafana → **IncidentLens: SLOs and error budgets** → **Latency error budget remaining** and **Latency burn rate (1 h)**.
2. **Why slow?** The same steps as [incidentlens-high-latency.md](incidentlens-high-latency.md#triage): **P95/P99 latency**, **CPU throttling**, **Request rate**, and slow traces in Tempo (`{ resource.service.name = "orders" && duration > 500ms }`).
3. **Fast or slow burn?**
   - **Fast:** a sudden change, such as a deploy, CPU starvation or a chaos test.
   - **Slow:** often gradual: growing data making a query slower, or a limit that's slightly too small. Compare P95 over the last few days.

## Likely causes

CPU throttling (by far the most common here: [incidentlens-cpu-throttling.md](incidentlens-cpu-throttling.md)), a slow dependency, more traffic, memory pressure, or injected latency (Milestone 4.6).

## Mitigate

1. **Started with a deploy:** roll back ([gitops.md, Roll back](../gitops.md#roll-back)).
2. **CPU-starved:** restore or raise the CPU limit through Git ([incidentlens-cpu-throttling.md](incidentlens-cpu-throttling.md#mitigate)).
3. **A chaos or starvation test:** end it (resume the app in Argo CD).

## Verify

- **Latency burn rate (1 h)** below 1; P95 back to normal.
- The alerts clear (fast: minutes; slow: ~30 minutes). The budget refills only as the 7-day window moves on.

## After

Apply the [error budget policy](../slo.md#error-budget-policy) if the budget went below 25%. Write a postmortem for any fast burn ([postmortems/README.md](../postmortems/README.md)). Measured example of a CPU-starvation latency burn: [slo.md, Measured](../slo.md#measured-2026-12-05).
