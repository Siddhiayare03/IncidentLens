# Runbook: IncidentLensHighErrorRate

**Severity:** critical · **Fires when:** more than 5% of requests return HTTP 5xx for 5 minutes (with more than ~3 requests/minute) · Rule: `incidentlens.availability` in `deploy/helm/incidentlens-monitoring/rules/incidentlens-alerts.yaml`

First: acknowledge the incident ([README, step 2](README.md#how-to-respond-to-any-incident)).

## Meaning

The service is running but failing requests with server errors (5xx = *its* fault, not the client's). 4xx errors (bad input, not found) don't count.

## Impact

Users see errors on some or all actions. It uses up the availability error budget: the `AvailabilityBudgetFastBurn` alert often fires as well ([incidentlens-availability-budget-burn.md](incidentlens-availability-budget-burn.md)).

## Triage

1. **Which route, since when?** Grafana → **Service Overview** → **Responses by status code** and **Server error rate (5xx)**. Did it start suddenly (a deploy, a dependency) or grow slowly (resources)?
2. **What error?** Grafana → Explore → Loki:
   ```
   {namespace="incidentlens", app="orders"} | json | level="ERROR"
   ```
   Open a line: the `exception` field has the error and the `trace_id` links to its trace.
3. **Where in the request?** Grafana → Explore → Tempo:
   ```
   { resource.service.name = "orders" && span.http.status_code >= 500 }
   ```
   The red span is where it failed (e.g. a SQL query for incident-manager).
4. **Recent deploy?**
   ```powershell
   git log --oneline -5 -- deploy/helm/values
   kubectl --context kind-incidentlens -n argocd get applications
   ```

## Likely causes

| Cause | How to confirm |
|---|---|
| Bad deploy (a bug in the new version) | The errors start within minutes of a `Deploy sha-…` commit; the exception points at new code |
| A dependency failing (e.g. PostgreSQL for incident-manager) | Errors like `OperationalError` / `Database unavailable`; the dependency's pod isn't healthy |
| Resource exhaustion (memory, connections) | `MemoryNearLimit` / `OOMKilled` / `CPUThrottling` alerts for the same service; pool timeout errors |
| Bad configuration | A specific feature fails with a config error after a values-file change |

## Mitigate

1. **Errors started with a deploy:** roll back first, investigate after ([gitops.md, Roll back](../gitops.md#roll-back)).
2. **Dependency down:** restore the dependency (for PostgreSQL: [database.md, Troubleshooting](../database.md#troubleshooting)).
3. **Resource exhaustion:** see the matching runbook ([memory](incidentlens-oom-killed.md), [CPU](incidentlens-cpu-throttling.md)).
4. Add a note on the incident with the exception you found: it is the root cause evidence for the postmortem.

## Verify

- **Server error rate (5xx)** back near 0 % on the dashboard.
- No new `level="ERROR"` lines in Loki.
- The alert clears (it looks at the last 5 minutes, so wait ~5 minutes); the incident auto-resolves.

## Escalate

If no deploy, dependency or resource explains it, capture one failing trace and its log line in an incident note: that is the starting point for a code fix through a pull request.
