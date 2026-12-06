# Runbook: IncidentLensHighLatency

**Severity:** warning · **Fires when:** the P95 latency is above 500 ms for 5 minutes (with more than ~3 requests/minute) · Rule: `incidentlens.availability` in `deploy/helm/incidentlens-monitoring/rules/incidentlens-alerts.yaml`

First: acknowledge the incident ([README, step 2](README.md#how-to-respond-to-any-incident)).

## Meaning

The slowest 5% of requests take longer than half a second. Requests still succeed, but slowly.

## Impact

Users wait. A lasting slowdown uses up the latency error budget ([incidentlens-latency-budget-burn.md](incidentlens-latency-budget-burn.md)), and very slow requests can turn into timeouts (errors).

## Triage

1. **How bad, which service?** Grafana → **Service Overview** → **P95 latency** and **P99 latency**. Did it start suddenly or creep up?
2. **Starved of CPU?** Same dashboard → **CPU throttling**. Throttling above ~50% explains slowness ([incidentlens-cpu-throttling.md](incidentlens-cpu-throttling.md)).
3. **More traffic?** **Request rate**: a jump in traffic with the same resources means more waiting.
4. **Where does the time go?** Grafana → Explore → Tempo:
   ```
   { resource.service.name = "orders" && duration > 500ms }
   ```
   Open a slow trace: the longest span is the slow step (a SQL query, a call to another service, the code itself).

## Likely causes

| Cause | How to confirm |
|---|---|
| CPU throttling (CPU limit too low for the load) | **CPU throttling** panel high; `IncidentLensCPUThrottling` firing |
| A slow dependency (database query) | In the trace, a child span (e.g. `SELECT incidents`) takes most of the time |
| Traffic increase | **Request rate** went up when latency did |
| Memory pressure | **Memory used vs limit** near 100% |
| Injected latency (chaos test, Milestone 4.6) | A drill is running: check the incident notes and Argo CD (paused app?) |

## Mitigate

1. **Recent deploy made it slow:** roll back ([gitops.md, Roll back](../gitops.md#roll-back)).
2. **CPU-starved:** raise `resources.limits.cpu` in `deploy/helm/values/<service>.yaml` through a pull request, or add a replica (`replicaCount`). Both go through Git so Argo CD keeps them.
3. **A chaos test:** end the test (resume the app in Argo CD).

## Verify

- **P95 latency** back under 500 ms (normally under ~50 ms here).
- The alert clears after ~5 minutes below the threshold.

## Escalate

If one specific query or code path is slow, record the trace ID in an incident note and fix it in code (an index, a cache, less work per request).
