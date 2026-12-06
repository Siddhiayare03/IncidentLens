# Runbook: IncidentLensIncidentWebhookFailing

**Severity:** warning · **Fires when:** Alertmanager failed to deliver alerts to incident-manager (`POST /webhooks/alertmanager`) in the last 10 minutes, for 5 minutes · Rule: `incidentlens.pipeline` in `deploy/helm/incidentlens-monitoring/rules/incidentlens-alerts.yaml`

## Meaning

The incident pipeline itself is broken. Alerts still reach **Discord** (that's how you got this one), but **incidents are not being recorded**: no incident to acknowledge, and MTTR and history have gaps.

You can't acknowledge this one in incident-manager (that's what is broken). Keep notes elsewhere and add them to an incident by hand afterwards.

## Impact

No user impact. Incident tracking is blind: other alerts during this time only exist in Discord.

## Triage

```powershell
kubectl --context kind-incidentlens -n incidentlens get pods -l app.kubernetes.io/name=incident-manager
kubectl --context kind-incidentlens -n incidentlens get pod postgres-0
```

Expected when healthy: both `1/1 Running`.

What does Alertmanager say? (Run in PowerShell, not Git Bash.)

```powershell
kubectl --context kind-incidentlens -n monitoring logs alertmanager-monitoring-kube-prometheus-alertmanager-0 -c alertmanager --tail 200 | Select-String webhook
```

| Error in Alertmanager's log | Meaning |
|---|---|
| `401 Unauthorized` | The token differs between the two `incident-manager-webhook` Secrets |
| `503 Service Unavailable` | incident-manager runs but its database is down |
| `connection refused`, `no such host` | incident-manager has no ready pod, or the URL is wrong |
| `context deadline exceeded` | incident-manager is too slow (database very slow?) |

incident-manager's side:

```powershell
kubectl --context kind-incidentlens -n incidentlens logs deploy/incident-manager --tail 50 | Select-String "Rejected|Database unavailable|ERROR"
```

`Rejected webhook call: missing or wrong token` confirms a token mismatch.

## Likely causes

incident-manager down or not ready; PostgreSQL down; the token Secrets differ (recreated in only one namespace); a wrong URL after an Alertmanager config change.

## Mitigate

1. **incident-manager or PostgreSQL down:** follow [incidentlens-no-available-pods.md](incidentlens-no-available-pods.md) for incident-manager, and [database.md, Troubleshooting](../database.md#troubleshooting) for PostgreSQL.
2. **Token mismatch:** recreate both Secrets with the same new token and restart both sides: [incident-manager.md, Create the webhook token](../incident-manager.md#create-the-webhook-token-once-per-cluster).
3. **Wrong URL:** compare the receiver URL in `deploy/monitoring/kube-prometheus-stack-values.yaml` with the service (`http://incident-manager.incidentlens.svc:8004/webhooks/alertmanager`).

## Verify

- Alertmanager's log shows no new webhook errors.
- The failure counter stops growing. In Prometheus (port 9090) → **Query**: `increase(alertmanager_notifications_failed_total{integration="webhook"}[10m])` falls to 0 after 10 minutes.
- The alert clears about 10 minutes after the last failure.

## After fixing

Alerts still firing are delivered again on Alertmanager's next repeat (within 1 hour) and open their incidents then. Alerts that **started and ended** during the outage are lost: create those incidents by hand (`POST /incidents`, with `started_at` from Discord) if they matter.
