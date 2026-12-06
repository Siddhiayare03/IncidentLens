# Runbook: IncidentLensOOMKilled

**Severity:** warning · **Fires when:** a container's last exit was `OOMKilled` and it restarted in the last 10 minutes · Rule: `incidentlens.kubernetes` in `deploy/helm/incidentlens-monitoring/rules/incidentlens-alerts.yaml`

First: acknowledge the incident ([README, step 2](README.md#how-to-respond-to-any-incident)).

## Meaning

The container used more memory than its limit (128Mi by default, `resources.limits.memory`), so the Linux kernel killed it (exit code 137), and Kubernetes restarted it.

## Impact

Every in-flight request on that pod failed at the moment of the kill. If it repeats, the service is in a crash loop ([incidentlens-container-restarting.md](incidentlens-container-restarting.md)).

## Triage

```powershell
$svc = "orders"     # from the alert
kubectl --context kind-incidentlens -n incidentlens describe pod -l app.kubernetes.io/name=$svc | Select-String -Context 0,4 "Last State"
```

Expected: `Reason: OOMKilled`, `Exit Code: 137`.

**What does the memory curve look like?** Grafana → **Service Overview** → **Memory used vs limit**, last 6 hours:

| Shape | Meaning |
|---|---|
| Climbs steadily, drops at each restart (saw-tooth) | A **memory leak**: something keeps growing (a cache, a list) |
| Flat, then a sudden spike | **One expensive request** or a burst of work |
| Always close to the limit | The **limit is too low** for normal use |

Any matching requests? Grafana → Explore → Loki, around the kill time:

```
{namespace="incidentlens", app="orders"} | json
```

## Likely causes

| Cause | How to confirm |
|---|---|
| Memory leak (new code) | Saw-tooth curve; started after a deploy |
| Spike from a large request or traffic burst | **Request rate** jumped at the same time |
| Limit too low | Normal usage sits above ~90% (`MemoryNearLimit` fires often) |
| OOM chaos test (Milestone 4.6) | A drill is running (incident notes, paused Argo CD app) |

## Mitigate

1. **Started with a deploy:** roll back ([gitops.md, Roll back](../gitops.md#roll-back)).
2. **Limit really too low:** raise `resources.limits.memory` in `deploy/helm/values/<service>.yaml` (e.g. `192Mi`) through a pull request. Only if normal use needs it: raising the limit hides a leak instead of fixing it.
3. **Chaos test:** end it.

## Verify

- No new `OOMKilled` in `describe pod` for 10 minutes; RESTARTS stops growing.
- Memory curve stays below ~80% of the limit.
- The alert clears 10 minutes after the last restart; the incident auto-resolves.

## Escalate

A leak needs a code fix: note the curve's growth rate (MiB per hour) and the deploy where it started on the incident.
