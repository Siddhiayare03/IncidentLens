# Runbook: IncidentLensPostgresConnectionsHigh

**Severity:** warning · **Fires when:** more than 80% of PostgreSQL's `max_connections` (100) have been in use for 5 minutes · Rule: `incidentlens.database` in `deploy/helm/incidentlens-monitoring/rules/incidentlens-alerts.yaml`

First: acknowledge the incident ([README, step 2](README.md#how-to-respond-to-any-incident)).

## Meaning

Almost all database connections are taken. At 100%, PostgreSQL refuses new ones (`sorry, too many clients already`): that is **connection exhaustion**, chaos scenario 4.

Normal use is far below the limit. Each app pod keeps at most **10** connections (a pool of 5 plus 5 extra under load, `app/db.py`), and there is one orders pod and one incident-manager pod: about 20 at most. Something unusual is holding connections.

## Impact

None yet. At 100%, requests that need a *new* connection fail: orders answers **503**, incident-manager becomes not ready. Pods that already hold pooled connections keep working for a while.

## Triage

**Who holds the connections?** (In PowerShell.)

```powershell
kubectl --context kind-incidentlens -n incidentlens exec postgres-0 -c postgres -- psql -U postgres -c "SELECT datname, usename, application_name, state, count(*) FROM pg_stat_activity WHERE backend_type = 'client backend' GROUP BY 1,2,3,4 ORDER BY 5 DESC"
```

Expected on a healthy cluster: a few rows for `orders` and `incidents`, mostly `idle`, adding up to 20 or less.

| Pattern | Meaning |
|---|---|
| Many `idle` for one database | More pods than usual (each brings its own pool): check replicas |
| Many `idle in transaction` | An app opens transactions and doesn't finish them (a bug, or a hung request) |
| Many `active` | Slow queries piling up: the database itself is slow (CPU, locks) |
| An unknown `usename` or `application_name` | Someone or something else connected (a psql session, a chaos test) |

How many app pods are there?

```powershell
kubectl --context kind-incidentlens -n incidentlens get deploy orders incident-manager
```

Grafana → Explore → Prometheus: `pg_stat_database_numbackends{namespace="incidentlens"}` (connections per database over time: when did it start?).

## Likely causes

| Cause | How to confirm |
|---|---|
| Too many replicas (e.g. orders scaled to 10 × 10 connections) | `READY 10/10` above; connections jumped when it was scaled |
| Connection leak in new code | Count grows steadily after a deploy, `idle in transaction` |
| Slow queries holding connections | Many `active`; P95 latency up; `IncidentLensCPUThrottling` for postgres |
| Connection-exhaustion chaos test (Milestone 4.6) | A drill is running: incident notes, a paused Argo CD app |

## Mitigate

1. **Too many replicas:** scale back through Git (`replicaCount` in `deploy/helm/values/<service>.yaml`); with Argo CD paused for a drill, resume it.
2. **Leak after a deploy:** roll back ([gitops.md, Roll back](../gitops.md#roll-back)). Restarting the leaking pod frees its connections right away (temporary):
   ```powershell
   kubectl --context kind-incidentlens -n incidentlens rollout restart deployment/orders
   ```
3. **A stray session** (not an app): end it, by its `pid` from `pg_stat_activity`:
   ```powershell
   kubectl --context kind-incidentlens -n incidentlens exec postgres-0 -c postgres -- psql -U postgres -c "SELECT pg_terminate_backend(<pid>)"
   ```
4. Don't just raise `max_connections`: each connection costs memory (the pod has 512Mi), and it hides the real cause.

## Verify

The query above shows about 20 or fewer client connections; the alert clears 5 minutes after the share drops under 80%.

## Escalate

If the apps really need more connections (more replicas for real load), put a connection pooler (PgBouncer) in front of PostgreSQL instead of raising the limit: a design change through a pull request.
