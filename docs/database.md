# PostgreSQL: the IncidentLens database

IncidentLens stores incidents and orders in **PostgreSQL**, a relational database. It runs inside
the kind cluster as one pod, `postgres-0`, in the `incidentlens` namespace. Argo CD deploys it from
Git (`deploy/postgres/`). Two services use it, each with its own login and its own database:
**incident-manager** (database `incidents`, [incident-manager.md](incident-manager.md)) and, since
Milestone 4.5, **orders** (database `orders`, [below](#orders-on-postgresql-milestone-45)).
A sidecar exporter publishes the database's own health metrics to Prometheus.

## Concepts in plain English

| Term | Meaning here |
|---|---|
| **Database server** | The Postgres program in the `postgres-0` pod. It can hold several databases. |
| **Database** | A named set of tables. Ours: `incidents` and `orders`. |
| **Role** | A database login. `postgres` is the superuser (administration only). Each app has its own: `incident_manager` owns only `incidents`, `orders` owns only `orders`. `postgres_exporter` can only read statistics. |
| **StatefulSet** | Like a Deployment, but for stateful apps: the pod keeps a fixed name (`postgres-0`) and its own disk. |
| **PersistentVolumeClaim (PVC)** | A request for disk space. `data-postgres-0` (1 GiB) holds the database files, and survives pod restarts and deletions. |
| **NetworkPolicy** | A firewall rule between pods. Only incident-manager, orders and the provisioning Job may connect to port 5432; only Prometheus may read the metrics port 9187. |
| **Migration** | A versioned script that creates or changes tables. Each app runs its own, not Postgres (see [incident-manager.md](incident-manager.md#migrations)). |
| **Provisioning Job** | A small one-off pod that creates roles and databases added after the first start (see [below](#provisioning-job)). |
| **Exporter** | A helper program that reads Postgres' statistics and publishes them as Prometheus metrics. |

## How it fits together

```
 incident-manager pod ──┐  TCP 5432                ┌─ postgres-0 pod (StatefulSet) ───────────┐
   password: Secret     ├─────────────────────────►│ postgres  (Postgres 19)                   │
   postgres-credentials │  allowed by the          │   db "incidents"  owner incident_manager  │
                        │  NetworkPolicy           │   db "orders"     owner orders            │
 orders pod ────────────┤                          │   /var/lib/postgresql ◄── PVC (1 GiB)     │
   password: Secret     │                          │        ▲ local socket, no password        │
   orders-db-credentials│                          │ exporter (sidecar)  :9187 /metrics ───────┼──► Prometheus
                        │                          └───────────────────────────────────────────┘
 postgres-provision ────┘  (Argo CD PostSync Job: creates the orders and exporter roles)
                              payments, inventory, traffic-generator → blocked
```

## Files

| File | Purpose |
|---|---|
| `deploy/postgres/statefulset.yaml` | The Postgres pod: image `postgres:19.0-trixie`, non-root (uid 999), read-only root filesystem, probes, 1 GiB volume, plus the **exporter sidecar** (`postgres-exporter` v0.21.1). `Prune=false`, so Argo CD never deletes it. |
| `deploy/postgres/service.yaml` | The address `postgres.incidentlens.svc:5432`, and the metrics port 9187. |
| `deploy/postgres/provision-job.yaml` | The [provisioning Job](#provisioning-job): roles `orders` and `postgres_exporter`, database `orders`. |
| `deploy/postgres/servicemonitor.yaml` | Tells Prometheus to scrape the exporter. |
| `deploy/postgres/init-configmap.yaml` | `01-app-role.sh`: runs **once**, on the first start, and creates the `incident_manager` role and the `incidents` database. |
| `deploy/postgres/networkpolicy.yaml` | Port 5432 only from incident-manager, orders and the provisioning Job; port 9187 only from Prometheus. |
| `deploy/argocd/apps/postgres.yaml` | The Argo CD Application. |

## Create the passwords (once per cluster)

The passwords live only in a Kubernetes Secret you create by hand, never in Git. This function
makes two random 32-character passwords and puts them straight into the Secret, so you never see,
type or paste them. Paste it into PowerShell (it only defines two functions):

```powershell
function New-RandomPassword {
    $bytes = [byte[]]::new(24)
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    [Convert]::ToBase64String($bytes).Replace('+', 'x').Replace('/', 'y')
}
function New-PostgresSecret {
    kubectl --context kind-incidentlens -n incidentlens create secret generic postgres-credentials `
        --from-literal=postgres-password=$(New-RandomPassword) `
        --from-literal=app-password=$(New-RandomPassword)
}
New-PostgresSecret
```

- `RandomNumberGenerator`: the cryptographically secure random source of Windows/.NET.
- 24 random bytes become 32 characters (base64). `+` and `/` are swapped for letters so the password is safe inside a connection URL.

Expected: `secret/postgres-credentials created`. Verify (shows sizes, not values):

```powershell
kubectl --context kind-incidentlens -n incidentlens describe secret postgres-credentials
# app-password:       32 bytes
# postgres-password:  32 bytes
```

> **Important:** Postgres reads these passwords only on its **first start**, when the data folder is
> empty. Changing the Secret later does **not** change the passwords inside the database. See
> [Change a password](#change-a-password).

### The orders password (Milestone 4.5)

A second Secret, used by orders and by the provisioning Job. Create it **before** the 4.5 changes
reach the cluster (with the `New-RandomPassword` function above already defined in this window):

```powershell
function New-OrdersDbSecret {
    kubectl --context kind-incidentlens -n incidentlens create secret generic orders-db-credentials `
        --from-literal=password=$(New-RandomPassword)
}
New-OrdersDbSecret
kubectl --context kind-incidentlens -n incidentlens describe secret orders-db-credentials
# password:  32 bytes
```

Unlike the first two, this password **can** be changed through the Secret: the provisioning Job
sets it in the database on every run (see [Change a password](#change-a-password)).

## Install

Argo CD installs it from Git (`deploy/argocd/apps/postgres.yaml`), once the Secret exists. Check:

```powershell
kubectl --context kind-incidentlens -n incidentlens get statefulset,pod,pvc -l app.kubernetes.io/name=postgres
kubectl --context kind-incidentlens -n incidentlens get pvc data-postgres-0
```

Expected: `postgres-0   1/1   Running` and `data-postgres-0   Bound   ...   1Gi`.
On the first start the log shows the init script:

```powershell
kubectl --context kind-incidentlens -n incidentlens logs postgres-0 | Select-String "Created role|ready to accept"
# Created role incident_manager and database incidents
# ... database system is ready to accept connections
```

## Orders on PostgreSQL (Milestone 4.5)

Until 4.5, orders kept orders in a Python dict: every restart or deploy lost them all. Now:

- **Database `orders`, role `orders`**, created by the [provisioning Job](#provisioning-job). The role owns only its own database; it can't open `incidents`, and `incident_manager` can't open `orders`.
- **Table `orders`** (`services/orders/migrations/versions/0001_create_orders.py`): UUID id, customer, item, quantity (CHECK 1–100), status (CHECK `created`), created_at (indexed). Created by orders' own migrations init container, the same way as incident-manager's.
- **`GET /orders` is paged:** `limit` (1–200, default 50) and `offset`, newest first. Before, it returned every order; with a table that grows forever, that would get slower every day.
- **Database problems answer 503** "Database unavailable", also when every pooled connection is busy (connection exhaustion), so the error-rate and SLO alerts see them.
- **orders' `/ready` does *not* check the database**, unlike incident-manager's. If the database fails, orders stays in its Service and answers 503, which the availability SLO counts. If `/ready` failed instead, Kubernetes would stop sending it requests and clients would get "connection refused", which orders' own metrics never see (the blind spot in [slo.md](slo.md#our-slis-and-slos)). incident-manager is internal and has no SLO, so for it "not ready" is the clearer signal.
- **The traffic generator creates one order every ~30 s** (about 2,900 small rows a day), so the write path is used all the time.

## Provisioning Job

`init-configmap.yaml` runs **only on the first start**, so it can't add a role to an existing
database. `deploy/postgres/provision-job.yaml` can: it is an Argo CD **PostSync hook**, a Job that
Argo CD runs after every sync of the `postgres` app, once the StatefulSet is healthy.

Its SQL is **idempotent**: it creates what is missing and changes nothing else, so running it again
is always safe. It:

1. creates role `orders` if missing, and sets its password from `orders-db-credentials`;
2. creates database `orders` (owner `orders`) if missing, and revokes `CONNECT` from everyone else;
3. creates role `postgres_exporter` if missing, with `pg_monitor` (read statistics only) and no password.

Check the last run:

```powershell
kubectl --context kind-incidentlens -n incidentlens get job postgres-provision
kubectl --context kind-incidentlens -n incidentlens logs job/postgres-provision
```

Expected: `COMPLETIONS 1/1`, and the log ends with `Provisioned: role and database orders, role postgres_exporter`.

Run it again (for example after changing the orders password): sync the app.

```powershell
kubectl --context kind-incidentlens -n argocd patch application postgres --type merge --patch-file deploy/argocd/sync-now.yaml
```

## Database metrics (postgres-exporter)

The `exporter` sidecar in `postgres-0` reads Postgres' statistics through the local socket and
publishes them on port 9187. Prometheus scrapes them every 30 s (`servicemonitor.yaml`); the
series carry `service="postgres"`.

| Metric | Meaning |
|---|---|
| `pg_up` | 1 = the exporter can query Postgres, 0 = it can't |
| `pg_stat_database_numbackends{datname}` | Open connections per database |
| `pg_settings_max_connections` | The limit (100) |
| `pg_stat_database_xact_commit` / `_xact_rollback` | Transactions committed / rolled back (counters) |
| `pg_database_size_bytes{datname}` | Size of each database |

- **Alerts:** `IncidentLensPostgresDown` (`pg_up == 0`, or `pg_up` missing because the pod is gone, for 1 minute; critical) and `IncidentLensPostgresConnectionsHigh` (over 80% of `max_connections` for 5 minutes, warning): see [alerts.md](alerts.md) and their runbooks.
- **Dashboard:** Service Overview → **PostgreSQL** row: connections per database as a share of the limit, and transactions per second.
- **Why a sidecar, with no password:** it shares the pod with Postgres, so it reaches the database through the local socket, where the official image trusts local users. Over the network every login needs a password, and `postgres_exporter` has none, so it can't be used from outside the pod. It may only read statistics (`pg_monitor`), never data.
- **Reserved connections for monitoring (since 4.6):** Postgres runs with `reserved_connections=3` (`statefulset.yaml`) and the provisioning Job grants `pg_use_reserved_connections` to `postgres_exporter`. Without it, a full database locked out the exporter too: in the connection-exhaustion drill the connection metrics vanished and **no alert fired** at 100 % ([chaos.md](chaos.md#what-the-drills-found)). Of the 100 connections, 94 are for normal roles, 3 for the exporter, 3 for superusers. Changing this setting restarts Postgres.
- **No readiness probe on the sidecar, on purpose:** a pod is ready only when all its containers are, so a stuck exporter would take the database out of its Service.
- `kubectl exec/logs postgres-0` without `-c` uses the `postgres` container (the pod's `default-container` annotation); add `-c exporter` for the sidecar.

## Connect with psql

`psql` is Postgres' command-line client. It is already inside the pod, and connecting through the
local socket needs no password:

```powershell
kubectl --context kind-incidentlens -n incidentlens exec -it postgres-0 -- psql -U postgres -d incidents
```

Useful commands at the `incidents=#` prompt:

| Command | Shows |
|---|---|
| `\dt` | The tables |
| `\d incidents` | The columns, indexes and constraints of a table |
| `SELECT id, service, severity, status, created_at FROM incidents ORDER BY created_at DESC LIMIT 10;` | The latest incidents |
| `SELECT * FROM alembic_version;` | Which migration the database is at |
| `SELECT count(*) FROM pg_stat_activity WHERE datname = 'incidents';` | Open connections to the database |
| `\c orders` then `SELECT count(*) FROM orders;` | Switch to the orders database; count its orders |
| `\q` | Quit |

Use this for looking, not for changing data: changes should go through the API, so they appear
in the incident timeline.

From your PC (for a GUI tool such as DBeaver), forward the port. The NetworkPolicy doesn't block
it, because port-forward enters through the pod's own network namespace:

```powershell
kubectl --context kind-incidentlens -n incidentlens port-forward svc/postgres 5432:5432
```

## Change a password

**orders:** replace the Secret, then sync the postgres app (the [provisioning Job](#provisioning-job) sets the new password in the database) and restart orders:

```powershell
kubectl --context kind-incidentlens -n incidentlens delete secret orders-db-credentials
New-OrdersDbSecret
kubectl --context kind-incidentlens -n argocd patch application postgres --type merge --patch-file deploy/argocd/sync-now.yaml
kubectl --context kind-incidentlens -n incidentlens rollout restart deployment/orders
```

**incident_manager** (set by the first-start script, not the Job): the Secret and the database must change together:

```powershell
# 1. Change it inside the database (the prompt asks for the new password twice, input hidden):
kubectl --context kind-incidentlens -n incidentlens exec -it postgres-0 -- psql -U postgres -c "\password incident_manager"
# 2. Replace the Secret's app-password with the same value, then restart the app so it reads it:
kubectl --context kind-incidentlens -n incidentlens rollout restart deployment/incident-manager
```

## Backups (not automated yet)

The data lives on the kind node's disk. Deleting the cluster (`kind delete cluster`) deletes it.
A manual backup, written to your PC:

```powershell
kubectl --context kind-incidentlens -n incidentlens exec postgres-0 -c postgres -- pg_dump -U postgres -Fc incidents > incidents.dump
kubectl --context kind-incidentlens -n incidentlens exec postgres-0 -c postgres -- pg_dump -U postgres -Fc orders > orders.dump
```

> Use PowerShell 7.4 or later (`pwsh`) for this: Windows PowerShell 5.1's `>` converts the binary dump to text and breaks it.

Keep the files **outside** the repository folder (they hold incident data). Check that a dump
is complete without restoring anything: `pg_restore --list` reads its table of contents.

```powershell
Get-Content incidents.dump -AsByteStream -Raw | kubectl --context kind-incidentlens -n incidentlens exec -i postgres-0 -c postgres -- pg_restore --list | Select-String 'TABLE DATA'
# expected for incidents: 7 tables (alembic_version, incident_alerts, incident_events, incidents,
#   rca_reports, remediation_audit, remediations)
```

### Restore

Tested in the C5-5 rebuild test: the backup of the main cluster restored into a new cluster
gave the same 23 incidents, 13 RCA reports and 21 audit rows, and the same statistics.
`$Ctx` is the cluster to restore into ([rebuild.md](rebuild.md#the-cluster-name)).

```powershell
# 1. Stop the only writer of the incidents database. Pause Argo CD first (root app, then the
#    app), or self-heal would start incident-manager again (gitops.md, "Pause an app").
kubectl --context $Ctx -n argocd patch application incidentlens-root --type merge --patch-file deploy/argocd/pause-sync.yaml
kubectl --context $Ctx -n argocd patch application incident-manager --type merge --patch-file deploy/argocd/pause-sync.yaml
kubectl --context $Ctx -n incidentlens scale deployment incident-manager --replicas=0

# 2. Replace the database's contents with the backup, all or nothing.
Get-Content incidents.dump -AsByteStream -Raw | kubectl --context $Ctx -n incidentlens exec -i postgres-0 -c postgres -- pg_restore -U postgres -d incidents --clean --if-exists --single-transaction

# 3. Resume Argo CD: it switches auto-sync back on and starts incident-manager again.
kubectl --context $Ctx apply -f deploy/argocd/root-app.yaml
kubectl --context $Ctx -n argocd patch application incidentlens-root --type merge --patch-file deploy/argocd/sync-now.yaml

# 4. Check.
kubectl --context $Ctx -n incidentlens exec postgres-0 -c postgres -- psql -U postgres -d incidents -tAc "select count(*) from incidents"
```

- `--clean --if-exists` drops the tables that are there first (a new cluster already has empty
  ones, created by incident-manager's migrations); `--single-transaction` means a failure
  changes nothing.
- The tables keep their owner `incident_manager`: the role exists in every cluster (Postgres'
  first-start script creates it), so no ownership options are needed.
- Resume with the **root app** (step 3), not `sync-now.yaml` on incident-manager alone: that
  syncs once but leaves auto-sync off, with incident-manager still at 0 replicas (found in C5-5).
- The `orders` database works the same way, with `deployment orders` and the `orders` app;
  that one was not tested.

Automated backups (for example to S3) belong to the AWS phase.

## Security

- Passwords only in the hand-made Secret; never in Git, values files or logs (the app keeps it in a `SecretStr`).
- Each app uses its own role, not the superuser, and owns only its own database; `CONNECT` on the other databases is revoked from everyone else.
- The exporter role can only read statistics (`pg_monitor`) and has no password, so it can log in only from inside the pod.
- Non-root container, read-only root filesystem, all Linux capabilities dropped, no Kubernetes API token mounted.
- NetworkPolicy: only incident-manager, orders and the provisioning Job may reach port 5432; only Prometheus may reach 9187.
- ClusterIP Service: not reachable from outside the cluster.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `postgres-0` in `CreateContainerConfigError` | The Secret `postgres-credentials` is missing. Create it ([above](#create-the-passwords-once-per-cluster)); the pod starts by itself. |
| `postgres-0` in `Pending` | The volume can't be created. `kubectl describe pvc data-postgres-0`; on kind, check the `local-path-provisioner` pod in `local-path-storage`. |
| `password authentication failed for user "incident_manager"` in incident-manager's logs | The Secret was changed after the first start. See [Change a password](#change-a-password). |
| Changed `init-configmap.yaml`, nothing happened | The init scripts run only when the data folder is empty (first start). Make the change with `psql` instead. |
| incident-manager stuck in `Init:0/1` | Its migration step is waiting for the database: `kubectl logs deploy/incident-manager -c migrations`. It gives up after about a minute, and Kubernetes retries. |
| orders stuck in `Init:0/1`, its migrations log says `password authentication failed for user "orders"` | The provisioning Job hasn't run yet, or failed: `kubectl logs job/postgres-provision`. Usually the Secret `orders-db-credentials` was missing; create it and [run the Job again](#provisioning-job). |
| `postgres-provision` pod in `CreateContainerConfigError` | The Secret `orders-db-credentials` is missing ([create it](#the-orders-password-milestone-45)). |
| Exporter: `pg_up 0`, log says `role "postgres_exporter" does not exist` | The provisioning Job hasn't run yet; it does after the next sync. |
| Another pod gets `connection timed out` on port 5432 | The NetworkPolicy is doing its job. Add the pod's label to `networkpolicy.yaml` only if it really needs the database. |
| Start over with an empty database | Destroys all incidents: `kubectl delete statefulset postgres` then `kubectl delete pvc data-postgres-0`; Argo CD recreates the StatefulSet, and the init script runs again. |

## Measured (2026-12-06)

| Check | Result |
|---|---|
| First start (image download + initdb + init script) to Ready | under 1 minute |
| Delete `postgres-0` → back to Ready | 6 s; the incident and its 4 timeline events were still there |
| incident-manager during the Postgres restart | kept running, 0 restarts (connections are checked before use and reopened) |
| NetworkPolicy | from an orders pod: connection timed out; from incident-manager: connected |

## Measured (2026-12-07): orders on Postgres, and a database-down drill

| Check | Result |
|---|---|
| Delete the orders pod | the new pod still returned the oldest order (data survives restarts and deploys) |
| Isolation | role `orders` can't connect to `incidents`, and `incident_manager` can't connect to `orders` ("permission denied ... CONNECT privilege"); a payments pod can't reach port 5432 |
| Exporter | `pg_up` 1; one connection each from orders and incident-manager; ~0.33 orders commits/s |

**Drill:** Argo CD paused (root, then `postgres`), `kubectl scale statefulset postgres --replicas=0` at **T0 = 17:49:01 UTC**, Argo CD resumed at T0 + 6:31.

| Time | What happened |
|---|---|
| T0 + 0:19 | orders: every request **503** "Database unavailable" in ~180 ms; orders stays ready (by design). incident-manager **0/1 not ready** |
| T0 + 0:41 | `IncidentLensPostgresDown` pending, through `absent(pg_up)`: the whole pod is gone, so `pg_up` disappears rather than becoming 0 |
| **T0 + 1:41** | **`IncidentLensPostgresDown` fires** (time to detect) |
| from T0 + ~2 min | Alertmanager's first webhook to incident-manager: "connection refused"; it keeps retrying |
| T0 + 3:29 | `IncidentLensNoAvailablePods` fires for incident-manager |
| T0 + 4:08 | Alertmanager gives up on a first notification; `IncidentLensIncidentWebhookFailing` pending |
| T0 + 4:21 | orders `IncidentLensAvailabilityBudgetFastBurn` fires |
| T0 + 6:24 | orders `IncidentLensHighErrorRate` fires |
| T0 + 6:31 | Argo CD resumed; T0 + 6:41 `postgres-0` 2/2 ready (10 s) |
| T0 + 6:58 | the three incidents are created from the retries (postgres sev1, orders sev1, incident-manager sev2) |
| T0 + 7:11 | `IncidentLensPostgresDown` resolved; the postgres incident auto-resolved at T0 + 8:09 |
| T0 + ~9:08 | `IncidentLensIncidentWebhookFailing` fires, after recovery (its 10-minute window still holds the failures) |

Findings:

- **orders recovered by itself**, 0 restarts: `pool_pre_ping` throws away dead connections. All 46 orders were still there, and a new order was saved.
- **An outage of the shared database can't be recorded while it lasts**, because incident-manager uses the same database. Discord still receives the alerts; Alertmanager's retries create the incidents afterwards. Their `started_at` is when the alert fired (T0 + 1:41), not when the database stopped.
- `IncidentLensIncidentWebhookFailing` is a late "an incident record was missed" warning, not an early signal.
- orders' `HighErrorRate` fired after 6 minutes and kept firing for minutes after recovery: it averages over a 5-minute window. `IncidentLensPostgresDown` is the fast, precise signal.
