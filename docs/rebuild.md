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

### 2. Secrets (1 minute)

```powershell
./scripts/setup/new-cluster-secrets.ps1 -Context $Ctx
```

It creates the namespaces `monitoring` and `incidentlens` and the 10 Secrets with random
values that are never shown, and asks once (hidden input) for the Discord webhook URL. Expected:
10 lines `created ...`. Run it again at any time: existing Secrets are kept, never replaced.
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

### 7. Check everything

```powershell
./scripts/demo/preflight.ps1 -Context $Ctx
```

Expected: `RESULT: PASS`. Right after the deploy, a few WARN lines are normal for 5-10
minutes (pending alerts while pods start, Loki/Tempo not having data yet); run it again.
([demo.md](demo.md#if-the-preflight-is-not-green))

### 8. Optional

- Open the Argo CD UI and log in: [gitops.md](gitops.md#open-the-argo-cd-ui). Change the admin
  password, then delete `argocd-initial-admin-secret` ([security.md](security.md#known-limitations)).
- Grafana: [observability.md](observability.md).
- Restore the incident history from a backup: [database.md](database.md#backups-not-automated-yet).

## What is NOT rebuilt

| Missing after a rebuild | Why | Get it back |
|---|---|---|
| Incident history, RCA reports, remediation audit log | They live in PostgreSQL's volume | Restore a backup ([database.md](database.md#backups-not-automated-yet)) |
| Metrics, logs and traces from before | Kept only in the old cluster's volumes | Not needed: they are short-term data (8 days for metrics) |
| The Argo CD token for `sync_app` | Exists only during an approved live test | [remediation.md](remediation.md#the-argo-cd-token-c4b-for-sync_app) |

## Verified (rebuild test, C5-5)

Results are added here after the test.
