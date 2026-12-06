# Runbook: availability error budget burn

For two alerts, from `incidentlens.slo.alerts` in `deploy/helm/incidentlens-monitoring/rules/incidentlens-slo.yaml`:

| Alert | Severity | Fires when | Urgency |
|---|---|---|---|
| **IncidentLensAvailabilityBudgetFastBurn** | critical | burn rate > 14.4 over 1 h and the last 5 min, for 2 min | **Act now**: ~9% of the weekly budget per hour |
| **IncidentLensAvailabilityBudgetSlowBurn** | warning | burn rate > 6 over 6 h and the last 30 min, for 15 min | **Act today**: ~21% of the budget per 6 hours |

First: acknowledge the incident ([README, step 2](README.md#how-to-respond-to-any-incident)).

## Meaning

The service's availability SLO is **99.5% of requests without a 5xx error over 7 days**. The *error budget* is the 0.5% allowed to fail. The *burn rate* says how fast it's being spent: 1 = exactly on budget, 14.4 = the whole week's budget gone in ~12 hours. Background: [slo.md](../slo.md).

## Impact

Users are getting errors, enough to threaten the weekly objective. When the budget runs out, the [error budget policy](../slo.md#error-budget-policy) applies (only fixes, no features for that service).

## Triage

1. **How much budget is left, and since when is it burning?** Grafana → **IncidentLens: SLOs and error budgets** → **Availability error budget remaining** and **Availability burn rate (1 h)**.
2. **What's failing?** The same steps as [incidentlens-high-error-rate.md](incidentlens-high-error-rate.md#triage): which route (Service Overview → **Responses by status code**), which error (Loki), where (Tempo), recent deploy (`git log --oneline -5 -- deploy/helm/values`).
3. **Fast or slow burn?**
   - **Fast:** usually one clear event (a deploy, a dependency down). `HighErrorRate` usually fires too.
   - **Slow:** often one route or one pod among several failing a small share of requests. Look for the pattern in **Responses by status code** by route.

## Likely causes

A bad deploy, a broken dependency (PostgreSQL for incident-manager), resource exhaustion (memory, CPU, database connections), or a chaos test that's spending budget on purpose.

## Mitigate

1. **Fast burn with a recent deploy: roll back first**, investigate after ([gitops.md, Roll back](../gitops.md#roll-back)).
2. Otherwise mitigate the cause, using its runbook ([error rate](incidentlens-high-error-rate.md), [memory](incidentlens-oom-killed.md), [CPU](incidentlens-cpu-throttling.md)).
3. **Slow burn:** not an emergency, but fix it today; if one route is broken, a code fix through a pull request.

## Verify

- **Availability burn rate (1 h)** drops below 1.
- The fast-burn alert clears within minutes (its 5-minute window); the slow-burn one within ~30 minutes.
- The budget **does not refill immediately**: the 7-day window "forgets" the failed requests only after 7 days.

## After

If the budget went below 25%, apply the [error budget policy](../slo.md#error-budget-policy). Write a postmortem for any fast burn ([postmortems/README.md](../postmortems/README.md)).
