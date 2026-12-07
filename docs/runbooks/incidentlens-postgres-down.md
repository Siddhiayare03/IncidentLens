# Runbook: IncidentLensPostgresDown

**Severity:** critical · **Fires when:** for 1 minute, PostgreSQL doesn't answer the exporter (`pg_up == 0`), or the whole pod is gone (`pg_up` missing) · Rule: `incidentlens.database` in `deploy/helm/incidentlens-monitoring/rules/incidentlens-alerts.yaml`

First: acknowledge the incident ([README, step 2](README.md#how-to-respond-to-any-incident)). If incident-manager itself can't reach the database, it can't record or acknowledge anything: keep notes elsewhere and add them afterwards.

## Meaning

PostgreSQL, the database behind **orders** and **incident-manager**, isn't answering. Two cases:

- **The pod runs, the database doesn't answer:** the exporter sidecar reports `pg_up 0`.
- **The whole pod is gone** (scaled to 0, evicted, stuck `Pending`): the exporter is gone with it, so `pg_up` disappears instead of becoming 0. The alert covers this too (`absent()`).

If the pod runs but the exporter itself stops answering, `IncidentLensServiceDown` fires for service `postgres`: check `kubectl ... logs postgres-0 -c exporter`.

## Impact

- **orders:** every request answers **503** "Database unavailable" (`HighErrorRate` and the availability budget alerts follow within minutes). The pod stays in the Service on purpose (its `/ready` doesn't check the database), so the failures are counted by the SLO.
- **incident-manager:** not ready (its `/ready` checks the database), and `IncidentLensNoAvailablePods` fires for it. **This outage can't be recorded while it lasts:** Alertmanager's webhook gets "connection refused" and keeps retrying. Discord still gets every alert, so use it as your record. When the database is back, the retries create the incidents. Their `started_at`/`detected_at` is when the alert fired (Alertmanager's `startsAt`), not when they arrived, so the timeline stays right; set `started_at` by hand to when the database really stopped (the alert fires about 1–2 minutes later).
- `IncidentLensIncidentWebhookFailing` arrives **late**, about 9 minutes after the outage starts (Alertmanager first gives up after a few minutes of retries, then the rule waits 5 minutes), often after recovery. Short outages are over before it fires.
- **No data is lost:** it is on the volume `data-postgres-0`.

## Triage

```powershell
kubectl --context kind-incidentlens -n incidentlens get pod postgres-0
kubectl --context kind-incidentlens -n incidentlens get events --sort-by=.lastTimestamp | Select-String postgres
```

| What you see | Meaning |
|---|---|
| `2/2 Running` | It runs but doesn't answer (overloaded, stuck). Check its log |
| `1/2`, RESTARTS growing | The postgres container crashes. Its log says why |
| `CreateContainerConfigError` | A Secret it needs is missing (`postgres-credentials`) |
| `Pending` | Its volume can't be attached, or the node is full |
| No pod at all | The StatefulSet was scaled to 0 or deleted |

Its log (in PowerShell, not Git Bash):

```powershell
kubectl --context kind-incidentlens -n incidentlens logs postgres-0 -c postgres --tail 40
kubectl --context kind-incidentlens -n incidentlens logs postgres-0 -c postgres --previous --tail 40   # if it restarted
```

Does it answer from inside the pod?

```powershell
kubectl --context kind-incidentlens -n incidentlens exec postgres-0 -c postgres -- pg_isready -h 127.0.0.1
```

Expected when healthy: `127.0.0.1:5432 - accepting connections`.

## Likely causes

| Cause | How to confirm |
|---|---|
| Out of memory (limit 512Mi) | `describe pod postgres-0`: `Last State: Terminated, Reason: OOMKilled` |
| Disk full | Log: `No space left on device`; Grafana: `pg_database_size_bytes` growing |
| Scaled to 0 / deleted (drill or mistake) | `kubectl ... get statefulset postgres` shows `0/0`; Argo CD app `postgres` paused? |
| A config change that doesn't start | A recent change in `deploy/postgres/`; the log shows the error |
| Too many connections | Log: `sorry, too many clients already`: [incidentlens-postgres-connections-high.md](incidentlens-postgres-connections-high.md) |

## Mitigate

1. **Paused/scaled to 0 for a drill:** resume Argo CD ([gitops.md, Pause an app](../gitops.md#pause-an-app-drills-incidents)); it restores the StatefulSet.
2. **Stuck but running:** restart the pod. Safe: the data is on the volume, and the StatefulSet recreates `postgres-0` with the same volume (about 10–20 s):
   ```powershell
   kubectl --context kind-incidentlens -n incidentlens delete pod postgres-0
   ```
3. **Bad change in `deploy/postgres/`:** revert it in Git.
4. **Never** delete the PersistentVolumeClaim `data-postgres-0`: that deletes every incident and order.

## Verify

```powershell
kubectl --context kind-incidentlens -n incidentlens get pod postgres-0                               # 2/2 Running
kubectl --context kind-incidentlens -n incidentlens get pods -l app.kubernetes.io/name=incident-manager   # 1/1 again
```

- orders answers 200 again, without a restart (the connection pool reconnects by itself: `pool_pre_ping`).
- The outage's incidents appear in incident-manager within about a minute of incident-manager being ready again (Alertmanager's retries).
- The alert clears within about a minute.

## Escalate

Repeated OOMKills or a full disk need a capacity change in `deploy/postgres/statefulset.yaml` (memory limit, volume size) through a pull request. More: [database.md, Troubleshooting](../database.md#troubleshooting).
