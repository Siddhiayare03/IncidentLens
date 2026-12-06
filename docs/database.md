# PostgreSQL: the incident database

IncidentLens stores incidents in **PostgreSQL**, a relational database. It runs inside the
kind cluster as one pod, `postgres-0`, in the `incidentlens` namespace. Argo CD deploys it from
Git (`deploy/postgres/`). Today only the incident-manager service uses it
([docs/incident-manager.md](incident-manager.md)); Orders will follow in Milestone 4.5.

## Concepts in plain English

| Term | Meaning here |
|---|---|
| **Database server** | The Postgres program in the `postgres-0` pod. It can hold several databases. |
| **Database** | A named set of tables. Ours is `incidents`. |
| **Role** | A database login. `postgres` is the superuser (administration only); `incident_manager` is the app's own login and owns only the `incidents` database. |
| **StatefulSet** | Like a Deployment, but for stateful apps: the pod keeps a fixed name (`postgres-0`) and its own disk. |
| **PersistentVolumeClaim (PVC)** | A request for disk space. `data-postgres-0` (1 GiB) holds the database files, and survives pod restarts and deletions. |
| **NetworkPolicy** | A firewall rule between pods. Only incident-manager pods may connect to port 5432. |
| **Migration** | A versioned script that creates or changes tables. The app runs them, not Postgres (see [incident-manager.md](incident-manager.md#migrations)). |

## How it fits together

```
 incident-manager pod                              postgres-0 pod (StatefulSet)
 ┌──────────────────────────┐   TCP 5432         ┌─────────────────────────────┐
 │ init: python -m app.migrate ─────────────────►│ Postgres 19                 │
 │ app:  uvicorn (SQLAlchemy)  ─────────────────►│  db "incidents"             │
 └──────────────────────────┘  allowed by the    │  owner: incident_manager    │
   password: Secret            NetworkPolicy      │ /var/lib/postgresql ◄── PVC │
   postgres-credentials                            └─────────────────────────────┘
                                                       ▲ orders, payments, ... : blocked
```

## Files

| File | Purpose |
|---|---|
| `deploy/postgres/statefulset.yaml` | The Postgres pod: image `postgres:19.0-trixie`, non-root (uid 999), read-only root filesystem, probes, 1 GiB volume. `Prune=false`, so Argo CD never deletes it. |
| `deploy/postgres/service.yaml` | The address `postgres.incidentlens.svc:5432`. |
| `deploy/postgres/init-configmap.yaml` | `01-app-role.sh`: runs **once**, on the first start, and creates the `incident_manager` role and the `incidents` database. |
| `deploy/postgres/networkpolicy.yaml` | Only pods labelled `app.kubernetes.io/name: incident-manager` may connect. |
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
| `\q` | Quit |

Use this for looking, not for changing data: changes should go through the API, so they appear
in the incident timeline.

From your PC (for a GUI tool such as DBeaver), forward the port. The NetworkPolicy doesn't block
it, because port-forward enters through the pod's own network namespace:

```powershell
kubectl --context kind-incidentlens -n incidentlens port-forward svc/postgres 5432:5432
```

## Change a password

The Secret and the database must change together:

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
kubectl --context kind-incidentlens -n incidentlens exec postgres-0 -- pg_dump -U postgres -Fc incidents > incidents.dump
```

> Use PowerShell 7.4 or later (`pwsh`) for this: Windows PowerShell 5.1's `>` converts the binary dump to text and breaks it.

Automated backups (for example to S3) belong to the AWS phase.

## Security

- Passwords only in the hand-made Secret; never in Git, values files or logs (the app keeps it in a `SecretStr`).
- The app uses its own role, not the superuser. It owns only `incidents`; `CONNECT` on the other databases is revoked from everyone else.
- Non-root container, read-only root filesystem, all Linux capabilities dropped, no Kubernetes API token mounted.
- NetworkPolicy: only incident-manager pods may reach port 5432.
- ClusterIP Service: not reachable from outside the cluster.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `postgres-0` in `CreateContainerConfigError` | The Secret `postgres-credentials` is missing. Create it ([above](#create-the-passwords-once-per-cluster)); the pod starts by itself. |
| `postgres-0` in `Pending` | The volume can't be created. `kubectl describe pvc data-postgres-0`; on kind, check the `local-path-provisioner` pod in `local-path-storage`. |
| `password authentication failed for user "incident_manager"` in incident-manager's logs | The Secret was changed after the first start. See [Change a password](#change-a-password). |
| Changed `init-configmap.yaml`, nothing happened | The init scripts run only when the data folder is empty (first start). Make the change with `psql` instead. |
| incident-manager stuck in `Init:0/1` | Its migration step is waiting for the database: `kubectl logs deploy/incident-manager -c migrations`. It gives up after about a minute, and Kubernetes retries. |
| Another pod gets `connection timed out` on port 5432 | The NetworkPolicy is doing its job. Add the pod's label to `networkpolicy.yaml` only if it really needs the database. |
| Start over with an empty database | Destroys all incidents: `kubectl delete statefulset postgres` then `kubectl delete pvc data-postgres-0`; Argo CD recreates the StatefulSet, and the init script runs again. |

## Measured (2026-12-06)

| Check | Result |
|---|---|
| First start (image download + initdb + init script) to Ready | under 1 minute |
| Delete `postgres-0` → back to Ready | 6 s; the incident and its 4 timeline events were still there |
| incident-manager during the Postgres restart | kept running, 0 restarts (connections are checked before use and reopened) |
| NetworkPolicy | from an orders pod: connection timed out; from incident-manager: connected |
