# Runbook: IncidentLensRolloutStuck

**Severity:** warning · **Fires when:** for 5 minutes a Deployment runs more pods than it should (old and new side by side) and some of them are unavailable · Rule: `incidentlens.kubernetes` in `deploy/helm/incidentlens-monitoring/rules/incidentlens-alerts.yaml`

First: acknowledge the incident ([README, step 2](README.md#how-to-respond-to-any-incident)).

## Meaning

A rolling update started (a deploy, a config change, a restart) but the new pod never becomes
ready. Kubernetes keeps the old pod running and waits. A healthy rollout takes seconds.

Added in Milestone 4.6: in the bad-config chaos drill (a typo in orders' `DATABASE_HOST`) the
new pod waited in `Init` for 15 minutes and **no IncidentLens alert fired** ([chaos.md](../chaos.md#measured-2026-12-08-kind-cluster)).

## Impact

Usually **none yet**: the old pod still answers. But the change you wanted isn't live, and if
the old pod dies (a node restart, an eviction, the next deploy) there is no working pod left:
then `NoAvailablePods` fires and users are affected. That is why the incident is a **risk**
(sev4 on a tier-1 service), not an outage.

## Triage

```powershell
$svc = "orders"     # from the alert
kubectl --context kind-incidentlens -n incidentlens get pods -l app.kubernetes.io/name=$svc
```

Expected: one pod `Running 1/1` (old) and one that isn't ready (new). Its STATUS says where it is stuck:

| STATUS of the new pod | Meaning | Next step |
|---|---|---|
| `Init:0/1`, `Init:CrashLoopBackOff`, `Init:Error` | The `migrations` init container fails (it can't reach or update the database) | Its log, below |
| `CrashLoopBackOff`, `Error` | The app starts and exits (often invalid settings) | Its log with `--previous` |
| `Running 0/1` | It runs but `/ready` fails | `kubectl ... describe pod` → Events (readiness probe) |
| `ErrImagePull`, `ImagePullBackOff` | The image can't be pulled | [incidentlens-image-pull-failure.md](incidentlens-image-pull-failure.md) |
| `Pending` | No room on the node, or a missing volume/Secret | `get events` below |

Logs of the new pod (in PowerShell, not Git Bash):

```powershell
$new = kubectl --context kind-incidentlens -n incidentlens get pods -l app.kubernetes.io/name=$svc --sort-by=.metadata.creationTimestamp -o name | Select-Object -Last 1
kubectl --context kind-incidentlens -n incidentlens logs $new -c migrations --tail 20      # init container
kubectl --context kind-incidentlens -n incidentlens logs $new --tail 20                   # the app
kubectl --context kind-incidentlens -n incidentlens logs $new --previous --tail 20        # if it restarted
kubectl --context kind-incidentlens -n incidentlens get events --sort-by=.lastTimestamp | Select-String $svc
```

What changed? Compare the Deployment with Git:

```powershell
kubectl --context kind-incidentlens -n incidentlens get deployment $svc -o jsonpath='{range .spec.template.spec.containers[0].env[*]}{.name}={.value}{"\n"}{end}'
kubectl --context kind-incidentlens -n argocd get application $svc
git log -p -3 -- deploy/helm/values/$svc.yaml
```

## Likely causes

| Cause | How to confirm |
|---|---|
| Wrong setting (typo in a host, a missing variable) | A wrong database host: the migrations log repeats `Database not reachable yet (attempt N/30): connection timeout expired` (seen in the drill), then the init container restarts. A missing or invalid variable: a pydantic `validation error` |
| A change made by hand (`kubectl set env`, a drill) | The Deployment differs from Git; the Argo CD app is paused or OutOfSync |
| The database is full or down, so the migration can't connect | Log: `remaining connection slots are reserved` or `connection refused`; see the Postgres runbooks |
| A new version that crashes | The app log after a deploy commit |

## Mitigate

1. **Changed by hand or in a drill:** resume Argo CD so it puts the Deployment back as in Git
   ([gitops.md, Pause an app](../gitops.md#pause-an-app-drills-incidents)). Careful: Argo CD
   puts back *changed* fields, but doesn't remove a variable that was only *added* by hand;
   remove it with `kubectl ... set env deployment/$svc NAME-`.
2. **Bad change in Git:** revert the commit ([gitops.md, Roll back](../gitops.md#roll-back)).
3. **Database problem:** fix that first; the init container retries and the rollout finishes by itself.

Don't delete the old pod to "unstick" the rollout: it is the one still serving users.

**Suggested fix in Discord:** for a `bad_config` RCA the remediator proposes `sync_app`, which
helps only in case 1 ([remediation.md](../remediation.md)). It refuses `restart_deployment` while
a rollout is still in progress: a restart would pile a third version onto a stuck rollout.

## Verify

```powershell
kubectl --context kind-incidentlens -n incidentlens rollout status deployment/$svc --timeout=120s
kubectl --context kind-incidentlens -n incidentlens get pods -l app.kubernetes.io/name=$svc
```

Expected: `successfully rolled out` and exactly one pod, `1/1 Running`. The alert clears within
about a minute; the incident auto-resolves.

## Escalate

If the rollout can't be fixed quickly, roll back (Git revert) rather than leaving the service
one pod restart away from an outage.
