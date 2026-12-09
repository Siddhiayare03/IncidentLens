# Runbook: IncidentLensImagePullFailure

**Severity:** critical · **Fires when:** a container or init container has been stuck in `ErrImagePull` / `ImagePullBackOff` / `InvalidImageName` for 2 minutes · Rule: `incidentlens.kubernetes` in `deploy/helm/incidentlens-monitoring/rules/incidentlens-alerts.yaml`

First: acknowledge the incident ([README, step 2](README.md#how-to-respond-to-any-incident)).

## Meaning

Kubernetes can't download the container image, so the new pod never starts.

## Impact

Usually **no user impact yet**: during a rolling update, the old pod keeps serving until the new one is ready. But the deployment is stuck, and if the old pod dies there is nothing to replace it (then `NoAvailablePods` fires). On a fresh start with no old pod, it is a full outage.

**Why the incident is sev4 although the alert says `critical`:** the alert's label means "look at this now: a deploy is stuck". incident-manager rates the *incident* by user impact; image pull failures are a **risk** (nothing is broken for users yet), and risk on a tier-1 service is sev4 ([severity table](../incident-manager.md#severity-classification)). If users are affected, `NoAvailablePods` or `ServiceDown` fires too and raises the incident to sev1.

## Triage

```powershell
$svc = "orders"     # from the alert
kubectl --context kind-incidentlens -n incidentlens get pods -l app.kubernetes.io/name=$svc
```

Expected: one pod `Running` (the old one) and one in `ErrImagePull` or `ImagePullBackOff`; for incident-manager, `Init:ImagePullBackOff` (the `migrations` init container pulls the image first).

Which image, and why?

```powershell
kubectl --context kind-incidentlens -n incidentlens describe pod -l app.kubernetes.io/name=$svc | Select-String "Image:"
kubectl --context kind-incidentlens -n incidentlens get events --sort-by=.lastTimestamp | Select-String $svc | Select-String "Failed|not found|NotFound|unauthorized|BackOff"
```

| Message in the events | Meaning |
|---|---|
| `not found`, `NotFound`, `manifest unknown` | The tag doesn't exist in the registry |
| `unauthorized`, `denied` | The image is private (a new GHCR package is private until made public) |
| `InvalidImageName` | A typo that makes the name invalid |
| `i/o timeout`, `no such host` | Network problem reaching ghcr.io |

Does the tag exist?

```powershell
docker manifest inspect ghcr.io/siddhiayare03/incidentlens-$($svc):<tag>
```

Expected for a good tag: JSON describing the image. `manifest unknown` = it doesn't exist.

## Likely causes

| Cause | How to confirm |
|---|---|
| Wrong tag in `deploy/helm/values/<service>.yaml` (typo, edited by hand) | `git log -p -3 -- deploy/helm/values/$svc.yaml` |
| The image was never pushed (CI failed before the push) | GitHub → Actions: the run for that commit is red |
| A manual `kubectl set image` (a drill, a mistake) | The Deployment's image differs from Git; Argo CD shows **OutOfSync** (or the app is paused) |
| New package still private on GHCR | `unauthorized` in Events |

## Mitigate

1. **Manual change while the app is paused:** resume Argo CD; it sets the image from Git again:
   ```powershell
   kubectl --context kind-incidentlens apply -f deploy/argocd/root-app.yaml
   kubectl --context kind-incidentlens -n argocd patch application incidentlens-root --type merge --patch-file deploy/argocd/sync-now.yaml
   ```
2. **Wrong tag in Git:** revert the commit that set it ([gitops.md, Roll back](../gitops.md#roll-back)).
3. **Private package:** GitHub → your profile → **Packages** → the package → **Package settings** → **Change visibility** → Public.

**Suggested fix in Discord:** when the RCA says `bad_image`, the remediator proposes `sync_app`
for the service ([remediation.md](../remediation.md)). It only helps in case 1 (the app is
OutOfSync with Git); if Git holds the bad tag, its pre-check refuses and you revert instead.
Approve with `./scripts/remediation/remediate.ps1 -Approve <id> -Approver <name>` only after the
triage above agrees. (C4a: a dry run that reports what it would do.) A restart is never the fix
here: the remediator refuses `restart_deployment` while a pod waits for its image.

## Verify

```powershell
kubectl --context kind-incidentlens -n incidentlens get pods -l app.kubernetes.io/name=$svc -o custom-columns='POD:.metadata.name,STATUS:.status.phase,IMAGE:.spec.containers[0].image'
```

Expected: one `Running` pod with the right `sha-…` tag; the failed pod is gone. The alert clears within ~1 minute; the incident auto-resolves.

## Escalate

If a correct tag still can't be pulled (timeouts), check Docker Desktop's network and https://www.githubstatus.com.
