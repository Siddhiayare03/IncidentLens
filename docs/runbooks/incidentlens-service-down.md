# Runbook: IncidentLensServiceDown

**Severity:** critical · **Fires when:** Prometheus can't scrape **any** pod of a service for 2 minutes · Rule: `incidentlens.availability` in `deploy/helm/incidentlens-monitoring/rules/incidentlens-alerts.yaml`

First: acknowledge the incident ([README, step 2](README.md#how-to-respond-to-any-incident)).

## Meaning

Every pod of the service stopped answering on `/metrics`. Almost always the service also stopped answering users. One bad pod next to a working one does **not** fire this (see [image pull](incidentlens-image-pull-failure.md) and [restarting](incidentlens-container-restarting.md)).

## Impact

Total outage of the service: every request to it fails. Services that call it fail too.

## Triage

```powershell
$svc = "orders"     # from the alert
kubectl --context kind-incidentlens -n incidentlens get pods -l app.kubernetes.io/name=$svc
```

| What you see | Go to |
|---|---|
| No pods at all | [incidentlens-no-available-pods.md](incidentlens-no-available-pods.md) (`NoAvailablePods` fires too) |
| `CrashLoopBackOff`, RESTARTS growing | [incidentlens-container-restarting.md](incidentlens-container-restarting.md) |
| `ErrImagePull` / `ImagePullBackOff` | [incidentlens-image-pull-failure.md](incidentlens-image-pull-failure.md) |
| `Running`, `1/1`, few restarts | The process runs but doesn't answer: continue below |

Does it answer at all? (`8001` = orders; payments `8002`, inventory `8003`, incident-manager `8004`.)

```powershell
kubectl --context kind-incidentlens -n incidentlens port-forward svc/$svc 8001:8001    # in a second terminal, with the service's port
Invoke-RestMethod http://localhost:8001/health
Invoke-RestMethod http://localhost:8001/metrics | Select-Object -First 5
```

Expected when healthy: `status : ok`. A timeout means the process hangs.

## Likely causes

| Cause | How to confirm |
|---|---|
| Bad deploy (new version crashes or hangs) | `git log --oneline -5 -- deploy/helm/values`: did a deploy happen just before? Argo CD UI → app → **History** |
| Bad configuration (env variable, Secret) | `kubectl ... logs deploy/$svc --tail 50` shows a `ValidationError` at startup |
| Process hangs (deadlock, stuck on a dependency) | `/health` times out; logs stop; CPU flat |
| Prometheus can't reach the pod (rare: NetworkPolicy, ServiceMonitor change) | `/health` works through port-forward; Prometheus → **Status → Targets** shows the error |

## Mitigate

1. **Recent deploy?** Roll back: revert the bot's deploy commit ([gitops.md, Roll back](../gitops.md#roll-back)). Pods run the previous image within ~3 minutes.
2. **Hanging pod, no recent deploy:** delete the pod; the Deployment starts a fresh one (safe, Argo CD doesn't mind):
   ```powershell
   kubectl --context kind-incidentlens -n incidentlens delete pod -l app.kubernetes.io/name=$svc
   ```
3. Record what you did as a note on the incident.

## Verify

- `get pods`: `1/1 Running`, RESTARTS not growing.
- `/health` answers `ok`.
- The alert clears within ~1–2 minutes; incident-manager auto-resolves the incident.

## Escalate

If a rollback doesn't help, the cause is outside the service: the node (`kubectl --context kind-incidentlens get nodes`), Docker Desktop resources, or a shared dependency.
