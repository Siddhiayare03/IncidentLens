# Runbook: IncidentLensNoAvailablePods

**Severity:** critical · **Fires when:** a Deployment has had 0 available (ready) pods for 2 minutes · Rule: `incidentlens.availability` in `deploy/helm/incidentlens-monitoring/rules/incidentlens-alerts.yaml`

First: acknowledge the incident ([README, step 2](README.md#how-to-respond-to-any-incident)).

## Meaning

Kubernetes has no pod of this service that is ready to receive traffic. A pod counts as *available* only when its readiness probe (`/ready`) passes.

This alert catches what `ServiceDown` can't: with **no pods at all**, there is nothing to scrape, so `ServiceDown` stays silent.

## Impact

Total outage: every request to the service fails.

## Triage

```powershell
$svc = "payments"     # from the alert
kubectl --context kind-incidentlens -n incidentlens get deploy $svc
kubectl --context kind-incidentlens -n incidentlens get pods -l app.kubernetes.io/name=$svc
```

| What you see | Meaning |
|---|---|
| `READY 0/0` | Scaled to 0: on purpose (maintenance, a drill) or by mistake |
| Pods `Running` but `0/1` | Readiness probe failing: the app runs but says it isn't ready |
| `CrashLoopBackOff` | [incidentlens-container-restarting.md](incidentlens-container-restarting.md) |
| `ErrImagePull`, `Init:ImagePullBackOff` | [incidentlens-image-pull-failure.md](incidentlens-image-pull-failure.md) |
| `Pending` | No room on the node: the events (below) say `Insufficient cpu/memory` |
| `Init:0/1`, `Init:Error` (incident-manager) | Its migration can't reach the database: [incident-manager.md, Troubleshooting](../incident-manager.md#troubleshooting) |

Why is the probe failing?

```powershell
kubectl --context kind-incidentlens -n incidentlens get events --sort-by=.lastTimestamp | Select-String $svc    # look for "Readiness probe failed"
kubectl --context kind-incidentlens -n incidentlens logs deploy/$svc --tail 50
```

## Likely causes

| Cause | How to confirm |
|---|---|
| Scaled to 0 | `READY 0/0`; `kubectl ... get deploy $svc -o jsonpath='{.spec.replicas}'` prints `0` |
| A dependency is down (incident-manager: PostgreSQL) | `/ready` fails, the log says `Database unavailable`; `kubectl ... get pod postgres-0` |
| Bad deploy | Pods of the new version never become ready; recent `Deploy sha-…` commit |
| Node out of resources | Pods `Pending` with `Insufficient` in Events |

## Mitigate

1. **Scaled to 0 by mistake:** with Argo CD running, self-heal sets the replicas back from Git within seconds. If the app was paused, resume it ([gitops.md](../gitops.md#pause-an-app-drills-incidents)):
   ```powershell
   kubectl --context kind-incidentlens apply -f deploy/argocd/root-app.yaml
   kubectl --context kind-incidentlens -n argocd patch application incidentlens-root --type merge --patch-file deploy/argocd/sync-now.yaml
   ```
2. **Scaled to 0 on purpose:** silence the alert in Alertmanager for the maintenance window ([alerts.md, Silence an alert](../alerts.md#silence-an-alert)).
3. **Bad deploy:** roll back ([gitops.md, Roll back](../gitops.md#roll-back)).
4. **Dependency down:** fix the dependency first ([database.md, Troubleshooting](../database.md#troubleshooting)). The service becomes ready by itself once it's back.

## Verify

- `kubectl ... get deploy $svc` shows `READY 1/1`.
- The alert clears; the incident auto-resolves.

## Escalate

If pods stay `Pending`, the node is full: `kubectl --context kind-incidentlens describe node` → **Allocated resources**. Raise Docker Desktop's memory, or stop something.
