# GitOps: Argo CD

This guide covers how IncidentLens is deployed with **GitOps**: Git holds the desired state of the cluster, and **Argo CD**, running inside the cluster, makes the cluster match it.

> **The rule from now on:** to change what runs in the cluster, change Git (through a pull request). Don't use `helm upgrade` or `kubectl edit` on the services or on `incidentlens-monitoring`: Argo CD undoes manual changes within seconds.

## Concepts in plain English

| Term | Meaning |
|---|---|
| **GitOps** | Git is the single source of truth for what runs. Deploying = committing; rolling back = reverting a commit; the history is `git log` |
| **Argo CD** | A program inside the cluster that reads the repository, renders our Helm charts (like `helm template`) and applies the result |
| **Application** | An Argo CD object: "take *this path* of *this repo* and deploy it into *this namespace*". One per service, plus one for the monitoring chart |
| **App of apps** | One Application (`incidentlens-root`) whose only job is to create the other Applications from `deploy/argocd/apps/` |
| **AppProject** | A fence around a group of Applications: which repos, namespaces and resource types they may use |
| **Sync** | Making the cluster match Git. **Synced** = they match; **OutOfSync** = they differ |
| **Health** | Whether the deployed things work: **Healthy**, **Progressing** (e.g. a rollout in progress), **Degraded** (e.g. a pod can't start), **Missing** |
| **Self-heal** | Argo CD undoes changes made directly in the cluster (*drift*) |
| **Prune** | Things removed from Git are removed from the cluster |
| **Pull model** | Argo CD *pulls* from GitHub. GitHub never needs access to the cluster, and kind (which GitHub can't reach) works |

## How the loop works

```
 1. You merge a pull request into main
 2. CI: tests ✔ ─► build, scan, push images ghcr.io/.../incidentlens-<service>:sha-abc1234
 3. CI "Deploy" job: commits  tag: "sha-abc1234"  into deploy/helm/values/{orders,payments,inventory,incident-manager}.yaml
                    (as github-actions[bot]: "Deploy sha-abc1234 [orders, payments, inventory, incident-manager, investigator]")
 4. Argo CD (checks GitHub every 2–3 minutes) sees the new commit
 5. Argo CD renders deploy/helm/incidentlens-service with each values file ─► Deployment image changed
 6. Kubernetes rolling update: new pod pulls sha-abc1234 from GHCR, becomes ready, old pod is removed
```

Measured on the first real run: see [the end of this page](#measured).

- The bot's commit is pushed with GitHub's automatic token, and GitHub never starts CI for such a push, so it can't loop.
- CI also skips pushes to `main` that **only** change `deploy/helm/values/` (a revert of a deploy commit, a replica change): they need no new image, and Argo CD applies them directly. Without this, a rollback would trigger a build of the reverted commit and be deployed over within minutes.
- After every merge `main` gets one extra commit from the bot: **always `git pull` before starting new work**.
- Every merge to `main` is deployed (the kind cluster acts as a "dev" environment that follows `main`). Release tags (`v0.5.0`) still publish versioned images for later environments.

## Files

| File | Purpose |
|---|---|
| `deploy/argocd/argocd-values.yaml` | Our settings for installing Argo CD (small, no SSO, HTTP behind port-forward) |
| `deploy/argocd/project.yaml` | AppProject `incidentlens`: only this repo; only namespaces `incidentlens`, `monitoring` (and `argocd` for the root app); no cluster-wide resources |
| `deploy/argocd/root-app.yaml` | The app of apps (`incidentlens-root`), watching `deploy/argocd/apps/` |
| `deploy/argocd/apps/{orders,payments,inventory,incident-manager}.yaml` | One Application per service: chart `deploy/helm/incidentlens-service` + `deploy/helm/values/<service>.yaml` |
| `deploy/argocd/apps/postgres.yaml` | PostgreSQL from the plain manifests in `deploy/postgres/` ([database.md](database.md)). The StatefulSet has `Prune=false`, so Argo CD never deletes the database |
| `deploy/argocd/apps/incidentlens-monitoring.yaml` | Dashboards, alert rules and SLO rules chart, into `monitoring` |
| `deploy/argocd/apps/traffic.yaml` | Synthetic traffic generator (`deploy/traffic/`, plain YAML), into `incidentlens` ([slo.md](slo.md)) |
| `deploy/argocd/apps/network-policies.yaml` | The firewall rules between pods (`deploy/network/`, plain YAML), into `incidentlens` ([network.md](network.md)) |
| `deploy/argocd/pause-sync.yaml` | Patch used to [pause an app](#pause-an-app-drills-incidents) |
| `deploy/argocd/sync-now.yaml` | Patch that makes an app sync once, now (used to resume) |
| `.github/workflows/ci.yaml` (job `deploy`) | Writes the new image tag into Git after each merge |

**What Argo CD manages:** the 5 services (orders, payments, inventory, incident-manager, investigator), PostgreSQL, the traffic generator, the NetworkPolicies and `incidentlens-monitoring`. **What stays on Helm:** the monitoring tools themselves (kube-prometheus-stack, Loki, Alloy, Tempo) and Argo CD. Those are third-party, change rarely, and are installed once ([observability.md](observability.md), [logging.md](logging.md), [tracing.md](tracing.md)).

## Install (once per cluster)

Run from the `IncidentLens` folder.

### 1. Argo CD

```powershell
helm upgrade --install argocd oci://ghcr.io/argoproj/argo-helm/argo-cd --version 10.20.4 -n argocd --create-namespace -f deploy/argocd/argocd-values.yaml --kube-context kind-incidentlens --wait --timeout 10m
kubectl --context kind-incidentlens -n argocd get pods
```

Expected: 5 pods `Running` (`application-controller`, `applicationset-controller`, `redis`, `repo-server`, `server`) plus a `redis-secret-init` pod `Completed`. Argo CD uses about 350–450 MB.

**Changing Argo CD's own settings** (it is the one thing not deployed from Git by itself): edit
`deploy/argocd/argocd-values.yaml`, compare the render with `helm template` (same chart version)
before and after, then run the same `helm upgrade` command. Check first that the live settings
still match the file (it prints only the names of keys that differ, never values; exit code 0
means identical):

```powershell
helm get values argocd -n argocd --kube-context kind-incidentlens -o json |
    python scripts/gitops/compare-helm-values.py deploy/argocd/argocd-values.yaml
```

The preflight runs the same comparison (`Drift` lines), so a hand change to Argo CD that
never reached Git shows up as a FAIL.
Examples:
- On 2026-12-10 the controller's memory limit went from 512Mi to 768Mi (revision 2). The render
  differed in that one line, so only the controller restarted, and all apps stayed Synced.
- Revision 3 (C4b-1) added the Argo CD account `remediator` (API key only) with permission to
  sync incidentlens/orders, payments and inventory, and nothing else
  ([remediation.md](remediation.md#permissions)). `policy.default` stays empty, so an account
  gets no permissions unless a line grants them. (Applied first as revision 3 from a branch that didn't yet have the
  768Mi change, which put the limit back to 512Mi. Revision 4 applied both. The lesson: always
  compare the live values with the file first, as described above.)
- Revision 5 (C4b-1 fix) added `get` next to `sync` on the same three apps (Argo CD checks `get`
  before `sync`), and `accounts.remediator.enabled: "false"`: the account is disabled except
  during an approved live test (`scripts/remediation/argocd-account.ps1`,
  [remediation.md](remediation.md#the-argo-cd-account-disabled-by-default)). Before it, the live
  values matched `main` exactly, and the render differed only in `argocd-cm`, `argocd-rbac-cm`
  and the config checksum that restarts argocd-server, repo-server and the controller.
- Revision 6 (C4b-1) set `application.sync.requireOverridePrivilegeForRevisionSync: "true"`:
  syncing an app to anything other than its own target revision needs the `override`
  permission, which the remediator's account doesn't have
  ([remediation.md](remediation.md#permissions)). Live matched `main` before; the render
  differed only in that `argocd-cm` line and the config checksum.

### 2. Bootstrap: the project and the root app

```powershell
kubectl --context kind-incidentlens apply -f deploy/argocd/project.yaml -f deploy/argocd/root-app.yaml
kubectl --context kind-incidentlens -n argocd get applications
```

That is the only manual step besides the Secrets (Grafana, Discord, `postgres-credentials`: see [database.md](database.md#create-the-passwords-once-per-cluster)). The root app creates the other Applications from Git, and they deploy everything. After about a minute:

```
NAME                      SYNC STATUS   HEALTH STATUS
incident-manager          Synced        Healthy
incidentlens-monitoring   Synced        Healthy
incidentlens-root         Synced        Healthy
inventory                 Synced        Healthy
orders                    Synced        Healthy
payments                  Synced        Healthy
postgres                  Synced        Healthy
traffic                   Synced        Healthy
```

On a brand-new cluster, install the monitoring stack first ([observability.md](observability.md)): our charts create ServiceMonitor and PrometheusRule resources, which only exist once it's installed.

### Taking over from Helm (done once, in Milestone 3.3)

The services had been installed with `helm upgrade`. Argo CD renders the charts exactly as Helm did, so it **adopted** the running resources without restarting a single pod (same pod names and start times before and after). Helm's leftover records (`sh.helm.release.v1.*` Secrets) were then deleted with `kubectl delete secret -l owner=helm,name=<release>`. **Not** `helm uninstall`, which would have deleted the running services.

## Open the Argo CD UI

```powershell
kubectl --context kind-incidentlens -n argocd port-forward svc/argocd-server 8080:80
```

Open http://localhost:8080. Username `admin`; password:

```powershell
$s = kubectl --context kind-incidentlens -n argocd get secret argocd-initial-admin-secret -o jsonpath='{.data.password}'
[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($s))
```

The password is generated by Argo CD and stored only in the cluster. You can change it under **User Info → Update Password**; afterwards delete the initial secret: `kubectl --context kind-incidentlens -n argocd delete secret argocd-initial-admin-secret`.

What you see: one tile per Application with its sync and health status. Click one for a tree of everything it deployed (Deployment → ReplicaSet → Pod, Service, ServiceMonitor). **History and Rollback** lists every deployed Git commit. **Diff** shows exactly how the cluster differs from Git.

The UI is served over plain HTTP because it is only reachable through the port-forward on your own PC. A real installation would put HTTPS in front of it.

## Everyday operations

### Deploy a change
Merge a pull request. That's it. Follow it with:

```powershell
gh run watch                                                     # CI, ending with the Deploy job
git pull                                                         # get the bot's deploy commit
./scripts/gitops/wait-for-deploy.ps1                             # until every app runs it (next section)
```

By hand, the same information is in:

```powershell
kubectl --context kind-incidentlens -n argocd get applications  # OutOfSync → Synced, Progressing → Healthy
kubectl --context kind-incidentlens -n incidentlens get pods -o custom-columns='POD:.metadata.name,IMAGE:.spec.containers[0].image'
```

Don't want to wait for the 2–3 minute check? Press **Refresh** on the app in the UI, or:

```powershell
kubectl --context kind-incidentlens -n argocd annotate application orders argocd.argoproj.io/refresh=normal --overwrite
```

### Verify a deployment

"Argo CD says Synced" is not yet "the new version runs". Three things must all be true:

1. **Every app is at the new commit.** Each app checks GitHub on its own every 2–3 minutes, so
   after a merge they catch up one by one, over 2–8 minutes. Until an app has seen the new
   commit it still shows **Synced** (in step with the *old* commit), which looks like success.
2. **Synced and Healthy** at that commit.
3. **The pods run the image tag from Git, and the rollout has finished.** For a few seconds an
   app can be Synced/Healthy while the new pod is still starting.

`scripts/gitops/wait-for-deploy.ps1` checks all three every 15 seconds until they hold:

```powershell
git pull                                          # the bot's deploy commit must be in your checkout
./scripts/gitops/wait-for-deploy.ps1              # waits for the newest commit on main (max 10 min)
./scripts/gitops/wait-for-deploy.ps1 -Refresh     # the same, but asks Argo CD to check Git now
```

Expected output:

```
Waiting for 1a2b3c4 (Deploy sha-9f8e7d6 [orders, payments, inventory, incident-manager, investigator]) - timeout 10 min
Expected images: orders=sha-9f8e7d6, payments=sha-9f8e7d6, ...

[   3s] waiting for: orders@e6dc1d1, payments@e6dc1d1, incident-manager image sha-ea79b6c
[  20s] waiting for: payments@e6dc1d1, incident-manager rolling out
[  37s] DEPLOYED: all 11 apps Synced/Healthy at 1a2b3c4; all 6 services run their Git image.
```

`app@e6dc1d1` means the app is still at that (older) commit. The exit code is 0 when deployed and
1 on timeout, so it can be used in other scripts. Options: `-Revision <sha>` to wait for a
specific commit, `-TimeoutMinutes 15`.

What it changes: nothing, without `-Refresh`. With `-Refresh` it adds the annotation
`argocd.argoproj.io/refresh=normal` to the apps that are behind (at most once every 2 minutes per
app). That is what the **Refresh** button does: "look at Git now"; Argo CD removes the annotation
when done.

**If an app stays behind** after a refresh, look at its conditions:

```powershell
kubectl --context kind-incidentlens -n argocd get application orders -o jsonpath='{range .status.conditions[*]}{.type}: {.message}{"\n"}{end}'
```

| Condition | Meaning | Fix |
|---|---|---|
| `ComparisonError ... lookup github.com ... no such host` | Argo CD can't reach GitHub (network, or the PC just woke up). Sync status shows **Unknown**; the running version keeps serving | Wait; it retries by itself |
| `ComparisonError ... failed to generate manifest` | The chart or values don't render | See [Troubleshooting](#troubleshooting) |
| none, but the old commit | A cached answer | Hard refresh (re-reads everything; more work for Argo CD, so only when needed): `kubectl --context kind-incidentlens -n argocd annotate application orders argocd.argoproj.io/refresh=hard --overwrite` |

The demo preflight ([demo.md](demo.md)) runs the same checks once, without waiting, among its others.

### Roll back
Revert the bot's deploy commit in Git; Argo CD deploys the previous image:

```powershell
git pull
git log --oneline -5 -- deploy/helm/values     # find the bot's "Deploy sha-..." commit
git revert --no-edit <commit>
git push
```

Because the revert only changes `deploy/helm/values/`, CI doesn't run and nothing overwrites it: within ~3 minutes the pods run the previous image. When the fix is ready, merge it as usual and CI deploys the new image. To undo the rollback instead, revert the revert.

Pushing a revert directly to `main` is fine for an emergency rollback (it is still recorded and reviewable); for anything else use a pull request. Avoid **Rollback** in the UI for these apps: with automated sync enabled, Argo CD would just sync back to Git.

### Change a setting
Edit `deploy/helm/values/<service>.yaml` (or the chart) in a pull request. After the merge Argo CD applies it. A change only in `deploy/helm/values/` doesn't run CI on `main` (no new images), so it goes live with the images already running.

### See what is deployed and why

| Command | Shows |
|---|---|
| `kubectl ... -n argocd get applications` | Sync and health of every app |
| `kubectl ... -n argocd get application orders -o jsonpath='{.status.sync.revision}'` | The Git commit currently deployed |
| `kubectl ... -n argocd get application orders -o jsonpath='{.status.conditions}'` | Errors (e.g. a chart that doesn't render) |
| `kubectl ... -n argocd describe application orders` | Everything, including the last sync result and events |
| `kubectl ... -n argocd get application orders -o jsonpath='{range .status.history[*]}{.id} {.revision} {.deployedAt}{"\n"}{end}'` | Deployment history: which commit, when |

### Pause an app (drills, incidents)

Self-heal undoes manual changes, including deliberate ones such as a chaos experiment or an emergency fix. To pause one app (here `orders`), pause **the root app first, then the app**:

```powershell
kubectl --context kind-incidentlens -n argocd patch application incidentlens-root --type merge --patch-file deploy/argocd/pause-sync.yaml
kubectl --context kind-incidentlens -n argocd patch application orders --type merge --patch-file deploy/argocd/pause-sync.yaml
```

The app now shows **OutOfSync** when the cluster differs from Git, but leaves it alone. The other services keep deploying normally (each has its own Application); only changes to the files in `deploy/argocd/apps/` wait.

**Why the root app too:** the root app syncs by itself whenever a new commit has appeared on `main` (every merge brings one, plus the bot's deploy commit). That sync re-applies `orders.yaml` from Git, which switches its automated sync back on and ends the pause within seconds. Found in Milestone 3.4: pausing only `orders` lasted less than a second after a few deploy commits. The root app is applied by hand, so nothing undoes a pause on it.

To resume, re-apply the root app and let it sync once. It re-applies every app from Git, which switches their automated sync back on, and Argo CD then puts Git's state back:

```powershell
kubectl --context kind-incidentlens apply -f deploy/argocd/root-app.yaml
kubectl --context kind-incidentlens -n argocd patch application incidentlens-root --type merge --patch-file deploy/argocd/sync-now.yaml
kubectl --context kind-incidentlens -n argocd get applications     # all Synced again
```

(Don't resume with `kubectl apply -f deploy/argocd/apps/orders.yaml`: it drops the label that tells the root app it owns `orders`, leaving the root app **OutOfSync**. The sync above fixes that too.)

Always resume when you're done: a paused app silently stops receiving deployments.

**Self-heal has a blind spot: fields that were only *added* by hand.** Argo CD compares the live
object, Git and its own last apply (a "three-way diff"). A field Git also has, but with another
value (an image tag, `DATABASE_HOST`), is put back within seconds. A field that exists *only* in
the cluster (e.g. an extra environment variable from `kubectl set env`) counts as someone else's:
Argo CD leaves it and still shows **Synced**. Found in the 4.6 chaos drills
([chaos.md](chaos.md#what-the-drills-found)). Remove such a field by hand, e.g.
`kubectl ... set env deployment/payments CHAOS_LATENCY_MS-`.

## Security

- **AppProject fence:** Applications can only use this repository, only deploy into `incidentlens`, `monitoring` and `argocd`, and can't create cluster-wide resources (ClusterRoles, CRDs, Namespaces).
- **No credentials anywhere:** the repo and images are public; Argo CD's admin password exists only in the cluster; CI uses only its automatic `GITHUB_TOKEN`, with `contents: write` limited to the Deploy job.
- **Trust model:** whoever can merge to `main` decides what runs in the cluster. That is the point of GitOps, and why `main` should be protected by pull-request review.
- Argo CD itself needs wide permissions in the cluster (it creates things): protect its admin login.

## Troubleshooting

| Problem | Cause | Fix |
|---|---|---|
| App **OutOfSync** for a long time | Automated sync paused, or a sync error | `describe application <app>` → *Conditions* / *Operation State*; resume it if paused |
| App **Degraded** | Deployed, but a pod isn't healthy (e.g. `ImagePullBackOff`, `CrashLoopBackOff`) | Treat it like any failing pod: `kubectl describe pod` ([runbooks](runbooks/README.md)). Fix in Git, or revert the deploy commit |
| `ComparisonError` / `Unable to generate manifests` | The chart or values don't render | Run `helm template` locally with the same values; CI's Helm job should catch it before merge |
| New commit not deployed after 5 minutes | Argo CD hasn't checked yet, or the Deploy job didn't run | `gh run list --branch main` (did *Deploy* succeed?); `./scripts/gitops/wait-for-deploy.ps1 -Refresh` ([Verify a deployment](#verify-a-deployment)) |
| Deploy job: `Could not push the deploy commit` | Several merges at once kept changing `main` | Re-run the job: `gh run rerun <id> --failed` |
| My `kubectl` / `helm` change disappeared | Self-heal | Expected. Change Git, or [pause the app](#pause-an-app-drills-incidents) |
| A paused app un-paused itself | Only the app was paused; the root app synced after a new commit and re-applied it from Git | Pause the root app as well ([steps](#pause-an-app-drills-incidents)) |
| `incidentlens-root` **OutOfSync**, one app listed OutOfSync under it | That app was changed by hand (e.g. resumed with `kubectl apply -f deploy/argocd/apps/...`) | `kubectl ... -n argocd patch application incidentlens-root --type merge --patch-file deploy/argocd/sync-now.yaml` |
| `git push` rejected (`fetch first`) | The bot pushed a deploy commit to `main` | `git pull --rebase`, then push again |
| `application ... is not permitted in project` / `destination ... not permitted` | The app targets a namespace or repo outside the AppProject | Use an allowed namespace, or change `project.yaml` on purpose |
| Deploy slow, Argo CD alerts (`KubePodCrashLooping` on `argocd-application-controller-0`) | The controller was OOMKilled during a big sync: `kubectl ... -n argocd get pod argocd-application-controller-0 -o jsonpath='{.status.containerStatuses[0].lastState.terminated.reason}'` says `OOMKilled` | It restarts and finishes by itself. If it happens again, raise `controller.resources.limits.memory` (768Mi since 2026-12-10, after an OOM at 512Mi on a hard refresh of all 10 apps) |
| UI login fails | Wrong password, or the initial secret was deleted after a change | Use the password you set; reset with `argocd account update-password` via the CLI |

## Measured

The first GitOps deploys and drills (2026-12-04, local kind cluster):

| What | Result |
|---|---|
| Handover from Helm | 0 pods restarted; all 5 apps Synced/Healthy within ~10 s of the bootstrap |
| Self-heal | `kubectl scale deployment orders --replicas=3` undone in ~2 s |
| Pause / resume | Paused app kept a manual change (OutOfSync); re-applying its file restored Git's state in ~2 s |
| Pause, retested after deploy commits (2026-12-05) | Pausing only `orders` lasted < 1 s (the root app synced the new commits and re-applied it). With the root app paused too it held; resuming through the root app restored Git's state within 15 s |
| First GitOps deploy (merge of PR #5) | Merge → CI checks done in 33 s → images pushed at 1 min 42 s → bot commit `Deploy sha-8f31a6f` at 1 min 46 s → Argo CD rolled out the three services between 3 min 10 s and 5 min 22 s (each app checks GitHub at its own moment, every 2–3 min) |
| Second deploy (merge of PR #6) | Bot commit at 1 min 39 s; all pods on `sha-7d26453` at 7 min 55 s (waiting for Argo CD's next check is most of it) |
| Rollback: `git revert` of the bot's deploy commit, pushed to `main` | No CI run; all three services back on `sha-8f31a6f` 3 min 47 s after the push. Kubernetes reused the previous ReplicaSets |
| Roll forward: revert of the revert + **Refresh** annotation | All pods on `sha-7d26453` 19 s after the push |
| Alerts during the rollout | None fired (rolling update: a new pod is ready before the old one stops). `KubePodNotReady` and the CPU-throttling alerts go Pending for 1–2 minutes after each rollout, then clear |
