# Runbook: IncidentLensContainerRestarting

**Severity:** warning · **Fires when:** a container restarted more than 2 times in 15 minutes · Rule: `incidentlens.kubernetes` in `deploy/helm/incidentlens-monitoring/rules/incidentlens-alerts.yaml`

First: acknowledge the incident ([README, step 2](README.md#how-to-respond-to-any-incident)).

## Meaning

The container keeps exiting and Kubernetes keeps restarting it. After a few quick restarts, Kubernetes waits longer and longer between tries (`CrashLoopBackOff`).

## Impact

While it restarts, the pod serves nothing. With one replica that's a full outage in bursts (`ServiceDown` may fire too); with several, the others carry the load.

## Triage

```powershell
$svc = "inventory"     # from the alert
kubectl --context kind-incidentlens -n incidentlens get pods -l app.kubernetes.io/name=$svc
```

**Why did the last run end?** This is the key question:

```powershell
kubectl --context kind-incidentlens -n incidentlens describe pod -l app.kubernetes.io/name=$svc | Select-String -Context 0,4 "Last State"
```

| Last State: Reason (exit code) | Meaning | Go to |
|---|---|---|
| `OOMKilled` (137) | Used more memory than its limit | [incidentlens-oom-killed.md](incidentlens-oom-killed.md) |
| `Error` (1) | The program stopped with an error | Its log, below |
| `Error` (137) without OOM, and the events say `Liveness probe failed` | Kubernetes killed it because `/health` didn't answer | Below |
| `Completed` (0) | The program exited normally (it shouldn't) | Its log, below |

The events (probe failures, back-off) are not in `describe pod -l`; list them with:

```powershell
kubectl --context kind-incidentlens -n incidentlens get events --sort-by=.lastTimestamp | Select-String $svc
```

**What did it say before it stopped?** The log of the *previous* (crashed) run:

```powershell
$pod = kubectl --context kind-incidentlens -n incidentlens get pods -l app.kubernetes.io/name=$svc -o jsonpath='{.items[0].metadata.name}'
kubectl --context kind-incidentlens -n incidentlens logs $pod --previous --tail 40
```

## Likely causes

| Cause | How to confirm |
|---|---|
| Invalid configuration (missing env variable or Secret) | `ValidationError` / `Field required` at the end of the previous log |
| A bug at startup in a new version | A traceback in the previous log; a recent `Deploy sha-…` commit |
| Liveness probe too strict, or the app hangs | Events: `Liveness probe failed`; the app was slow to answer `/health` |
| Out of memory | Last State `OOMKilled` |

## Mitigate

1. **Started with a deploy:** roll back ([gitops.md, Roll back](../gitops.md#roll-back)).
2. **Configuration error:** fix the value in `deploy/helm/values/<service>.yaml` through a pull request, or create the missing Secret (see the service's guide). Never paste secret values into Git.
3. **Out of memory:** [incidentlens-oom-killed.md](incidentlens-oom-killed.md).

## Verify

- RESTARTS stops growing; the pod stays `1/1 Running` for several minutes.
- The alert clears once the last 15 minutes contain 2 or fewer restarts, so up to **15 minutes after the fix**. The incident auto-resolves then.

## Escalate

If it crashes without a useful log, run the same image locally (`docker run` with the same env variables) to reproduce, and note the findings on the incident.
