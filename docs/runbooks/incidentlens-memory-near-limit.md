# Runbook: IncidentLensMemoryNearLimit

**Severity:** warning · **Fires when:** a container has used more than 90% of its memory limit for 5 minutes · Rule: `incidentlens.kubernetes` in `deploy/helm/incidentlens-monitoring/rules/incidentlens-alerts.yaml`

First: acknowledge the incident ([README, step 2](README.md#how-to-respond-to-any-incident)).

## Meaning

An **early warning**: at 100% the container is OOMKilled ([incidentlens-oom-killed.md](incidentlens-oom-killed.md)). There is still time to act before users notice.

## Impact

None yet. Python may get slower as memory gets tight.

## Triage

```powershell
$svc = "orders"     # from the alert
kubectl --context kind-incidentlens -n incidentlens get deploy $svc -o jsonpath='{.spec.template.spec.containers[0].resources.limits.memory}'
```

Expected: `128Mi` (the default). A different value means someone changed it. (`kubectl top` doesn't work here: the cluster has no metrics-server. Prometheus has the numbers instead.)

Grafana → **Service Overview** → **Memory used vs limit**, over **the last 24 hours**:

| Shape | Meaning | What to do |
|---|---|---|
| Growing steadily | A leak: it **will** be OOMKilled | Find when it started (deploy?); plan a fix or rollback today |
| Flat near the limit | The limit is a bit too small for normal use | Raise the limit through Git |
| A recent jump that stays | More data or traffic | Check **Request rate**; raise the limit or add a replica |

## Likely causes

A memory leak in new code, more load than before, a limit set too tight, or an OOM chaos test (Milestone 4.6).

## Mitigate

1. **Leak from a recent deploy:** roll back ([gitops.md, Roll back](../gitops.md#roll-back)).
2. **Buy time** (leak, no fix yet): restart the pod; memory starts from zero again. Safe with Argo CD:
   ```powershell
   kubectl --context kind-incidentlens -n incidentlens rollout restart deployment/$svc
   ```
   Note on the incident that this is temporary: the leak will come back.
3. **Limit too tight:** raise `resources.limits.memory` in `deploy/helm/values/<service>.yaml` through a pull request.

## Verify

Memory below 90% for 5 minutes → the alert clears; the incident auto-resolves.

## Escalate

If it grows back after a restart, treat it as a leak: open an action item for a code fix in the postmortem.
