# Rebuild from scratch

Everything IncidentLens needs is in Git, except the Secrets (created by a script) and the
incident history (in PostgreSQL; see [Backups](database.md#backups-not-automated-yet)). This
page is the one ordered checklist from an empty PC to a green preflight. Each step links to
the guide that explains it.

Use it when the cluster is lost or broken, on a new PC, or to prove the setup is reproducible
(the C5-5 rebuild test, [results below](#verified-rebuild-test-c5-5)).

## Before you start

| Need | Check |
|---|---|
| Docker Desktop, running, with at least 6 GB of memory for its VM | `docker info --format '{{.MemTotal}}'` |
| kind, kubectl, Helm 3, Git, PowerShell 7 | `kind version; kubectl version --client; helm version --short; git --version; $PSVersionTable.PSVersion` |
| Python 3.12 with PyYAML (for the preflight's drift check) | `python -c "import yaml"` |
| Internet access (images from ghcr.io and docker.io, charts from OCI registries) | |
| The repository | `git clone https://github.com/Siddhiayare03/IncidentLens.git; cd IncidentLens` |
| The Discord webhook URL of your alerts channel ([notifications.md](notifications.md#1-create-the-discord-webhook-and-the-secret)) | |

Two clusters don't fit in 8 GB together. To rebuild **next to** an existing cluster, stop the
old one first (`docker stop incidentlens-control-plane`; it keeps its data, and
`docker start incidentlens-control-plane` brings it back).

## The cluster name

Every command below uses `$Ctx`. Set it once per PowerShell window:

```powershell
$Name = 'incidentlens'            # the normal cluster; 'incidentlens-rebuild' for a test
$Ctx  = "kind-$Name"
```

Using a variable keeps every command pointed at the same cluster. A command without
`--context` would go to whatever cluster `kubectl` currently points at.

## Steps

### 1. Create the cluster (about 1 minute)

```powershell
kind create cluster --config deploy/kind/kind-config.yaml --name $Name
kubectl --context $Ctx get nodes
```

Expected: one node, `Ready` after about 30 seconds. ([kubernetes.md](kubernetes.md#1-create-the-cluster-once))

`kind create` also makes the new cluster your **current** kubectl context. Every command here
names `$Ctx`, so that doesn't matter; after a test cluster, switch back with
`kubectl config use-context kind-incidentlens`.

### 2. Secrets (1 minute)

1. In Discord, **Copy Webhook URL** (channel ⚙️ → Integrations → Webhooks → your webhook).
2. **Type** (don't paste) the command, so the URL stays on the clipboard:

```powershell
./scripts/setup/new-cluster-secrets.ps1 -Context $Ctx
```

It creates the namespaces `monitoring` and `incidentlens` and the 10 Secrets with random
values that are never shown, reads the Discord URL from the clipboard and then clears it.
Expected: 10 lines `created ...`. Run it again at any time: existing Secrets are kept, never
replaced. (The URL is not asked for with hidden input: in VS Code's terminal, Ctrl+V doesn't
paste into a hidden prompt. Found in the rebuild test.)
([security.md](security.md#secrets-inventory) lists what each one is for.)

### 3. The admission policy (seconds)

```powershell
kubectl --context $Ctx apply -f deploy/policies/remediator-restart-only.yaml
```

A cluster-wide object, so Argo CD isn't allowed to create it. Apply it **before** Argo CD gives
the remediator its `patch` permission. ([remediation.md](remediation.md#the-admission-policy))

### 4. The monitoring stack (5-10 minutes, mostly downloads)

Prometheus, Grafana and Alertmanager first: the other charts need the types it creates
(ServiceMonitor, PrometheusRule).

```powershell
helm upgrade --install monitoring oci://ghcr.io/prometheus-community/charts/kube-prometheus-stack --version 94.4.1 -n monitoring -f deploy/monitoring/kube-prometheus-stack-values.yaml --kube-context $Ctx --wait --timeout 10m
helm upgrade --install loki oci://ghcr.io/grafana-community/helm-charts/loki --version 21.6.5 -n monitoring -f deploy/monitoring/loki-values.yaml --kube-context $Ctx --wait --timeout 10m
helm upgrade --install tempo oci://ghcr.io/grafana-community/helm-charts/tempo --version 3.2.1 -n monitoring -f deploy/monitoring/tempo-values.yaml --kube-context $Ctx --wait --timeout 8m
helm upgrade --install alloy oci://ghcr.io/grafana/helm-charts/alloy --version 1.16.0 -n monitoring -f deploy/monitoring/alloy-values.yaml --kube-context $Ctx --wait --timeout 5m
kubectl --context $Ctx -n monitoring get pods
```

Alloy last: it sends logs to Loki and traces to Tempo. Grafana's Loki and Tempo data sources
are already in the kube-prometheus-stack settings. Expected: every pod `Running`.
([observability.md](observability.md#install-the-monitoring-stack), [logging.md](logging.md#install), [tracing.md](tracing.md#install))

### 5. Argo CD (2-3 minutes)

```powershell
helm upgrade --install argocd oci://ghcr.io/argoproj/argo-helm/argo-cd --version 10.20.4 -n argocd --create-namespace -f deploy/argocd/argocd-values.yaml --kube-context $Ctx --wait --timeout 10m
kubectl --context $Ctx -n argocd get pods
```

Expected: 5 pods `Running` plus a `redis-secret-init` pod `Completed`. ([gitops.md](gitops.md#1-argo-cd))

### 6. Hand the repository to Argo CD (seconds, then 5-10 minutes of deploying)

```powershell
kubectl --context $Ctx apply -f deploy/argocd/project.yaml -f deploy/argocd/root-app.yaml
./scripts/gitops/wait-for-deploy.ps1 -Context $Ctx -Refresh -TimeoutMinutes 20
```

The root app creates the other 10 Applications from Git, and they deploy everything else:
the six services, PostgreSQL, the traffic generator, the dashboards and alert rules, and the
NetworkPolicies. Expected, at the end: `DEPLOYED: all 11 apps Synced/Healthy`.
([gitops.md](gitops.md#2-bootstrap-the-project-and-the-root-app))

**Expect 2-3 short incidents and Discord messages.** The alert rules arrive within seconds,
but PostgreSQL first downloads its image (about 2 minutes), and orders and incident-manager
wait for it. So `IncidentLensPostgresDown` and `IncidentLensNoAvailablePods` fire, open
incidents (with an RCA, usually `db_down`) and post to Discord, then resolve by themselves
within a few minutes. They are true for those minutes; nothing needs fixing.

### 7. Check everything

```powershell
./scripts/demo/preflight.ps1 -Context $Ctx
```

Expected: `RESULT: PASS`. Right after the deploy, a few WARN lines are normal for 5-10
minutes (pending alerts while pods start, Loki/Tempo not having data yet); run it again.
([demo.md](demo.md#if-the-preflight-is-not-green))

### 8. Before the first drill: close the startup incidents

incident-manager **reopens** a service's incident if new alerts arrive within 30 minutes of
it resolving (flapping, [incident-manager.md](incident-manager.md)). A drill on orders right
after a rebuild is then attached to the startup incident "orders has no available pods",
which already has an RCA, so no new RCA and no proposal follow (found in the rebuild test).
Either wait 30 minutes, or close the startup incidents (a resolved incident can be closed;
a closed one is never reopened):

```powershell
$job = Start-Job { kubectl --context $using:Ctx -n incidentlens port-forward svc/incident-manager 18004:8004 }
Start-Sleep 4
(Invoke-RestMethod 'http://localhost:18004/incidents?limit=20').items | Where-Object status -eq 'resolved' | ForEach-Object {
    Invoke-RestMethod -Method Patch "http://localhost:18004/incidents/$($_.id)" -ContentType 'application/json' -Body '{"status":"closed"}' |
        ForEach-Object { "$($_.id.Substring(0, 8)) $($_.title) -> $($_.status)" }
}
Stop-Job $job; Remove-Job $job -Force
```

Drills take the same `-Context`: `./scripts/chaos/chaos.ps1 -Scenario bad-image -Action Start -Context $Ctx`.

### 9. Optional

- Open the Argo CD UI and log in: [gitops.md](gitops.md#open-the-argo-cd-ui). Change the admin
  password, then delete `argocd-initial-admin-secret` ([security.md](security.md#known-limitations)).
- Grafana: [observability.md](observability.md).
- Restore the incident history from a backup: [database.md](database.md#restore).

## What is NOT rebuilt

| Missing after a rebuild | Why | Get it back |
|---|---|---|
| Incident history, RCA reports, remediation audit log | They live in PostgreSQL's volume | Restore a backup ([database.md](database.md#restore)) |
| Metrics, logs and traces from before | Kept only in the old cluster's volumes | Not needed: they are short-term data (8 days for metrics) |
| The Argo CD token for `sync_app` | Exists only during an approved live test | [remediation.md](remediation.md#the-argo-cd-token-c4b-for-sync_app) |

## Verified (rebuild test, C5-5)

2026-12-11, on the same PC: the main cluster was backed up (`pg_dump`) and stopped
(`docker stop`), and a second cluster `incidentlens-rebuild` was built with this page, from
`main` at `de5fcec`.

| Step | Time |
|---|---|
| 1. Cluster | 52 s |
| 2. Secrets | about 1 min (the person running it) |
| 3. Admission policy | under 1 s |
| 4. Monitoring stack | 6 min 43 s (kube-prometheus-stack 208 s, Loki 72 s, Tempo 41 s, Alloy 82 s) |
| 5. Argo CD | 73 s |
| 6. Deploy, root app to the last pod Ready | 2 min 44 s (PostgreSQL's image download alone took 2 min) |
| Startup incidents resolved, preflight | about 2 min more: **43 PASS, 1 WARN** (`CPUThrottlingHigh` pending while the services start) |

About **15 minutes** of commands and waiting; 25 minutes of wall-clock time including the
two fixes below.

| Check on the rebuilt cluster | Result |
|---|---|
| Preflight | 43 PASS; the only WARN was a pending alert while pods started |
| Secrets | 10 created; webhook token identical in both namespaces, the two remediation tokens different, both Discord Secrets the same URL (compared by hash, never shown) |
| `bad-image` drill (after closing the startup incidents) | T0 12:25:00 → incident 12:28:13 → RCA `bad_image` 90 % 12:28:49 → automatic `sync_app` proposal (dry-run) 12:29:02 |
| Restore of the main cluster's backup | 23 incidents, 13 RCA reports, 21 audit rows; statistics identical to the main cluster (18 incidents in 30 days, 6 excluded, MTTR median 7 min, mean 16.9 min) |
| Back on the main cluster (`docker start`) | Node Ready after 12 s, all pods Ready after about 2 min, the same 23 incidents |

**What the test found, and what changed:**

| Finding | Fix |
|---|---|
| The Discord URL couldn't be pasted into the script's hidden prompt (VS Code terminal) | `new-cluster-secrets.ps1` reads it from the clipboard, like `notifications.md` |
| `wait-for-deploy.ps1` stopped with "deployments.apps orders not found" on a new cluster | It now waits for Deployments that don't exist yet |
| `chaos.ps1` could only target the main cluster | `-Context kind-*`, also in its printed "Stop with" hint |
| A rebuild opens 2-3 startup incidents, and a drill within 30 minutes is attached to one of them | Documented: steps 6 and 8 |
| `database.md` had a backup but no restore | [Restore](database.md#restore), tested here |
| Resuming one app with `sync-now.yaml` left auto-sync off and the app at 0 replicas | The restore resumes through the root app, as [gitops.md](gitops.md#pause-an-app-drills-incidents) says |
| `logging.md` and `tracing.md` still install charts with Helm that Argo CD deploys now | Marked as history, pointing here |
| `kind create` switches the current kubectl context | Noted in step 1 |
