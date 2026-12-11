# Controlled remediation (Phase 6.2, C4)

IncidentLens can now **propose** a fix for an incident, let **a person approve or reject it**,
and then have a separate service, the **remediator**, carry it out. Every step is recorded
in an audit log that cannot be edited.

> **Status: C4b-2 done; back in dry-run (2026-12-11).** Real execution was switched on only
> for the two approved live tests, and both **succeeded**: an inventory rolling restart
> (recovered in 15.1 s, 0 failed requests) and an orders bad-image drill fixed by an approved
> Argo CD sync (recovered in 5.0 s) ([Verified (C4b-2)](#verified-c4b-2-2026-12-11)).
> `REMEDIATION_MODE` is `dry-run` again and CI refuses `execute`: an approved remediation is
> pre-checked and reported as `dry_run`, and nothing changes. Switching execution on again needs
> a new approval.

## Contents

- [Why remediation is built like this](#why-remediation-is-built-like-this)
- [The pieces](#the-pieces)
- [The flow, step by step](#the-flow-step-by-step)
- [What it may do: the allowlist](#what-it-may-do-the-allowlist)
- [Pre-checks](#pre-checks)
- [Statuses and time limits](#statuses-and-time-limits)
- [The audit log](#the-audit-log)
- [Setup (once per cluster)](#setup-once-per-cluster)
- [Using it: remediate.ps1](#using-it-remediateps1)
- [API](#api)
- [Metrics](#metrics)
- [Permissions](#permissions)
- [Emergency stop](#emergency-stop)
- [Security](#security)
- [Verified in the cluster (2026-12-10)](#verified-in-the-cluster-2026-12-10)
- [Verified (C4b-1, 2026-12-10)](#verified-c4b-1-2026-12-10)
- [C4b: switching on execution](#c4b-switching-on-execution)
- [Troubleshooting](#troubleshooting)

## Why remediation is built like this

An automatic fix is useful only when it is right. A wrong one can make an incident worse:
for example, restarting pods that cannot pull their image turns one broken pod into many.
For that reason the design gives automation the **boring** parts and leaves **the decision** to a person:

| Automation does | A person does |
|---|---|
| Notices that an RCA names a cause with a known fix | Reads the proposal and the RCA |
| Proposes exactly one allowlisted action | Approves or rejects it (with their name) |
| Checks again, just before acting, that the action is still safe | |
| Performs **one** API request (C4b), then checks the recovery | Decides what to do if it didn't help |
| Records everything, posts to Discord | |

Rules that the code enforces (not just conventions):

- **Allowlist only.** Two actions (`sync_app`, `restart_deployment`) on three targets
  (orders, payments, inventory). It is checked in incident-manager, again in the remediator,
  and the Kubernetes Role can't touch anything else.
- **No commands.** The remediator builds one fixed Kubernetes/Argo CD API request from the action
  name. There is no shell, no `kubectl`, and no text from an RCA or an LLM is ever executed.
- **Human approval.** Approving needs a token that only a person has (it is not in any pod).
  The remediator can propose and report, never approve.
- **No retries, no automatic rollback, no chains.** One approval allows one action, once. If it
  doesn't help, the remediation is `failed` and a person decides what to do next.
- **The investigator stays read-only.** Remediation is a separate service with its own
  ServiceAccount.

## The pieces

```
                 RCA report (investigator)
                          │
                          ▼
 ┌──────────────── remediator (port 8006) ────────────────┐
 │ every 15 s:                                             │
 │  1. auto-propose: new RCA with a known fix ─────────────┼──► POST /incidents/{id}/remediations
 │  2. approved ones: claim → pre-checks → act* → verify ──┼──► POST /remediations/{id}/claim, /result
 └───────────────┬─────────────────────────────────────────┘
                 │ read / one request (C4b-2*)
                 ▼
   Kubernetes API (Deployments) · Argo CD Applications

 person ── scripts/remediation/remediate.ps1 ──► POST /remediations/{id}/approve | /reject
                                              ──► POST /incidents/{id}/remediations (manual proposal)

 incident-manager (port 8004): tables `remediations` and `remediation_audit` in PostgreSQL
 Discord: proposal message (with the approve command) and outcome message
                                                         * C4a: dry run, nothing is sent
```

- **incident-manager** stores the proposals and the audit log (migration `0004`), and enforces
  the lifecycle: who may do what, in which order, and within which time limit.
- **remediator** (`services/remediator`) has no endpoint that can trigger an action: only
  `/health`, `/ready`, `/metrics` and `GET /actions` (the allowlist, for reading). It *pulls* work from
  incident-manager. So a request from inside the cluster can't make it act. Only an approval stored in
  incident-manager can.
- **remediate.ps1** is the person's side: list, show, propose, approve, reject.

## The flow, step by step

1. **Proposal.** Two ways, and neither skips approval:
   - *Automatic* (`source: auto`): the remediator sees an RCA from the last 2 hours whose cause has a
     known fix (table below), for an active incident on orders, payments or inventory.
     It proposes **once** per incident + action + target, even if that proposal was later rejected.
   - *Manual* (`source: manual`): a person runs `remediate.ps1 -Propose ...`.
2. **Discord** shows the proposal with the exact approve and reject commands.
3. **Decision.** A person runs `-Approve <id> -Approver <name>` (or `-Reject`). The script shows the
   proposal first and asks for confirmation.
4. **Claim.** Within ~15 s the remediator claims it. The claim is atomic: two remediator pods
   could never both claim the same approval.
5. **Pre-checks** run again *now*, not when it was proposed (see below). One failure leads to `refused`,
   with the reason.
6. **Act.**
   - C4a: no action is taken. The result is `dry_run`, and `outcome.request` holds the exact
     request that would have been sent.
   - C4b-2 (execute): one request, then a recovery check for up to 5 minutes. The result is
     `succeeded` or `failed`. A restart is a PATCH to the Kubernetes API; a sync is a call to the
     Argo CD API, as the Argo CD account `remediator` ([Permissions](#permissions)), which is
     disabled except during an approved live test.
7. **Report** to incident-manager (it adds the audit row and the incident timeline event) and to Discord.

## What it may do: the allowlist

| Action | What it changes | Proposed automatically for these RCA causes | Why it helps |
|---|---|---|---|
| `sync_app` | Asks Argo CD to sync the Application to Git `main`: `POST /api/v1/applications/<app>/sync` on the Argo CD API (`prune: false`), as the Argo CD account `remediator` | `bad_image`, `bad_config` | The live image or setting differs from Git; syncing restores the Git version |
| `restart_deployment` | Sets the `kubectl.kubernetes.io/restartedAt` annotation on the Deployment's pod template: a rolling restart, the same thing `kubectl rollout restart` does | `dependency_unreachable` | Fresh pods open new connections once the dependency is back |

Targets: **orders, payments, inventory**. Not incident-manager, investigator, the remediator,
postgres or monitoring: a broken remediator must not be able to break the system that watches it.

**How disruptive is a restart?** Checked on inventory (2026-12-10): 1 replica, `RollingUpdate`
with `maxSurge: 25%` (rounds **up** to 1 extra pod) and `maxUnavailable: 25%` (rounds **down**
to 0). So Kubernetes starts the new pod, waits until its readiness probe (`GET /ready`, every
5 s) passes, and only then stops the old one. There is no PodDisruptionBudget and no `preStop`
delay: when the old pod gets SIGTERM, requests already routed to it can fail for a moment
before the Service stops sending it traffic. So: **no outage, but possibly a few failed
requests**. The live test in C4b-2 measures it (5xx during the restart) instead of assuming zero.

**Why `sync_app` is often not the answer:** Argo CD's self-heal already undoes manual changes
within seconds. A sync only matters when an app is **paused** (as in a drill) and OutOfSync.
If **Git itself** contains the bad change, a sync restores the bad version, so the pre-check
refuses with "the fix is to revert that commit (a person's decision)". A sync also cannot
remove a `CHAOS_*` variable that was added by hand: Argo CD only restores fields that Git sets.

## Pre-checks

They run immediately before acting, because the cluster may have changed since the proposal.
Every check is stored in `outcome.prechecks` as `{name, ok, detail}`.

| Check | Fails when |
|---|---|
| `allowlisted` | The action/target pair is not on the allowlist (also checked by incident-manager) |
| `incident_active` | The incident is no longer `open` or `acknowledged` |
| `target_cooldown` | Another remediation acted on the same target in the last 10 min |
| `hourly_limit` | 5 remediations already acted in the last hour (all targets) |
| `app_exists` (sync) | There is no Argo CD Application with that name |
| `app_out_of_sync` (sync) | The app is Synced, so a sync would change nothing (see above) |
| `no_operation_running` (sync) | Argo CD is already running an operation on the app |
| `deployment_exists` (restart) | There is no Deployment with that name |
| `no_rollout_in_progress` (restart) | The last rollout hasn't finished: a restart would pile onto it |
| `not_an_image_problem` (restart) | A pod waits with ImagePullBackOff / ErrImagePull / InvalidImageName: a restart can't fix that |

Only remediations that actually acted (`running`, `succeeded`, `failed`) count towards the
cooldown and the hourly limit. Refused ones and dry runs don't.

## Statuses and time limits

```
proposed ──approve──► approved ──claim──► running ──► succeeded | failed | refused | dry_run
    │                    │                   │
    ├──reject──► rejected│                   └── no result after 30 min ──► failed
    └── 60 min ──► expired ◄── 15 min ───────┘ (approved, never claimed)
```

| Limit | Default | Setting (incident-manager) |
|---|---|---|
| A proposal waits for a decision | 60 min | `REMEDIATION_PROPOSAL_TTL_MINUTES` |
| An approval waits to be claimed | 15 min | `REMEDIATION_APPROVAL_TTL_MINUTES` |
| A running remediation reports back | 30 min | `REMEDIATION_RUNNING_TIMEOUT_MINUTES` |

An old approval is never carried out: if nobody claims it in 15 min (for example, the remediator was down),
it expires, and the situation must be judged again. Only **one** active remediation
(`proposed`, `approved` or `running`) may exist per incident + action + target; this is a
unique index in the database.

If an incident is resolved while a proposal is waiting, approving it is refused (409).

## The audit log

Table `remediation_audit`: one row per step (`proposed`, `approved`, `rejected`, `claimed`,
`expired`, `succeeded`, `failed`, `refused`, `dry_run`), with the time, the actor (a person's name,
`remediator` or `incident-manager`), a message and details.

It is **append-only**. A PostgreSQL trigger rejects every `UPDATE` and `DELETE`, even from the
application itself, so a bug or a mistake can't rewrite history. Each step also adds a
`remediation` event to the incident's timeline, so it shows up in the postmortem draft.

## Setup (once per cluster)

Two **different** bearer tokens, each in its own Secret. Create them yourself; the commands never
print the values.

| Secret | Read by | Allows |
|---|---|---|
| `remediator-token` | incident-manager and the remediator | Proposing (as `auto`), claiming, reporting results |
| `remediation-approval-token` | incident-manager **only**, and `remediate.ps1` on your PC | Approving, rejecting, proposing (as `manual`) |

```powershell
function New-RemediationToken([string]$Name) {
    $bytes = [byte[]]::new(24)
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $token = [Convert]::ToBase64String($bytes).Replace('+', 'x').Replace('/', 'y')
    kubectl --context kind-incidentlens -n incidentlens create secret generic $Name --from-literal=token=$token
    Remove-Variable token
}
New-RemediationToken remediator-token
New-RemediationToken remediation-approval-token
```

Expected output:

```
secret/remediator-token created
secret/remediation-approval-token created
```

To check them by size only (the values are never printed):

```powershell
kubectl --context kind-incidentlens -n incidentlens describe secret remediator-token remediation-approval-token
```

Each should show `token: 32 bytes`.

Then restart incident-manager so it reads them. Secrets are read only when a pod starts:

```powershell
kubectl --context kind-incidentlens -n incidentlens rollout restart deployment incident-manager
```

- Both Secrets are **optional**. Without them, everything else keeps working, and the remediation
  endpoints answer `503 Remediation is not configured`. The remediator pod starts, logs an error and does nothing.
- If both Secrets hold the **same** value, incident-manager refuses all remediation requests (503),
  because then the remediator could approve its own proposals.
- **Rotate:** delete a Secret, create it again, and restart incident-manager (and the remediator,
  for `remediator-token`).
- Discord reuses the investigator's Secret `investigator-discord`. Without it, there are no messages.

### The Argo CD token (C4b, for `sync_app`)

The remediator syncs apps as the Argo CD account `remediator`
(`deploy/argocd/argocd-values.yaml`). That account can only **read and sync** orders, payments
and inventory, can't log in to the UI, and is **disabled** except during an approved live test
([The Argo CD account: disabled by default](#the-argo-cd-account-disabled-by-default)).
The token can be created while the account is disabled; it only works while it is enabled. It needs an API token, which only an Argo CD admin can
create. Do it in the Argo CD UI, then store the token in a Secret without displaying it:

1. Open the UI (`kubectl --context kind-incidentlens -n argocd port-forward svc/argocd-server 8080:80`,
   then http://localhost:8080) and log in as admin.
2. **First** paste this function into PowerShell and press Enter. It only defines the
   command; nothing happens yet. (Copying this block uses the clipboard, so do it *before*
   copying the token: in C4b-1 the block itself ended up in the Secret this way.)

```powershell
function New-ArgoCdTokenSecret {
    $token = (Get-Clipboard -Raw).Trim()
    # An Argo CD token is a JWT: three base64url parts joined by dots, nothing else.
    if ($token -notmatch '^eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$') {
        Remove-Variable token
        throw 'The clipboard does not hold an Argo CD token (eyJ...): copy it again, then rerun.'
    }
    kubectl --context kind-incidentlens -n incidentlens delete secret remediator-argocd-token --ignore-not-found
    kubectl --context kind-incidentlens -n incidentlens create secret generic remediator-argocd-token --from-literal=token=$token
    Set-Clipboard -Value ' '
    Remove-Variable token
    kubectl --context kind-incidentlens -n incidentlens rollout restart deployment remediator
}
```

3. **Settings → Accounts → remediator → Tokens → Generate New**. Set **Expires In** (for example
   `14d`, so a forgotten token stops working by itself), and click **Generate**. Copy the token
   with the copy button; don't paste it anywhere else.
4. Back in PowerShell, type `New-ArgoCdTokenSecret` and press Enter. It reads the clipboard,
   checks that it holds a token, replaces the Secret, clears the clipboard and restarts the
   remediator.

Expected: `secret/remediator-argocd-token created` and `deployment.apps/remediator restarted`.
`GET /actions` on the remediator then shows `"argocd_account_configured": true` and
`"argocd_token_rejected": false` (never the token). If the Secret holds anything that is not a
JWT, the remediator ignores it, logs `ARGOCD_TOKEN is not an Argo CD token` (without the value)
and `/actions` shows `"argocd_token_rejected": true`; the preflight reports it too.

- **Optional:** without it, `sync_app` is refused in execute mode (pre-check `argocd_account`);
  restarts and dry runs don't need it.
- **Revoke:** Settings → Accounts → remediator → delete the token. From that moment Argo CD
  rejects it (401), whatever the remediator does. Disabling the account
  (`argocd-account.ps1 -Disable`) rejects *all* its tokens at once.
- **Never print a token**, not even part of it: Argo CD's answer to "create token" contains the
  new token. Tests print status codes only.

The preflight (`scripts/demo/preflight.ps1`) checks that the remediator is healthy and in
dry-run and that the admission policy exists, and warns if a Secret is missing.

## Using it: remediate.ps1

```powershell
./scripts/remediation/remediate.ps1 -List                 # waiting: proposed, approved, running
./scripts/remediation/remediate.ps1 -List -All            # the last 50, any status
./scripts/remediation/remediate.ps1 -Show 3               # one, with its audit trail and outcome
./scripts/remediation/remediate.ps1 -Approve 3 -Approver "Siddhi" -Comment "RCA matches the dashboard"
./scripts/remediation/remediate.ps1 -Reject 3 -Approver "Siddhi" -Comment "Revert the commit instead"
./scripts/remediation/remediate.ps1 -Propose -IncidentId <incident uuid> -Action restart_deployment `
    -Target inventory -Reason "Pods kept stale connections after postgres came back" -Actor "Siddhi"
```

- It opens a temporary port-forward to incident-manager (local port 18004) and closes it at the end.
- `-Approve` shows the remediation first and asks `Are you sure...?`. Answer `Y` to approve.
  `-WhatIf` shows what would happen without approving.
- The approval token is read from the Secret only for `-Approve`, `-Reject` and `-Propose`. It is held
  as a SecureString and never printed.

Example `-Show` output after a C4a approval:

```
#3  dry_run    restart_deployment inventory  (incident 6f1c..., auto, proposed by remediator at ...)
     reason: RCA: dependency_unreachable (80 %): fresh pods open new connections once the dependency is back
     decided by Siddhi at ... - RCA matches the dashboard
     outcome: dry run: all 7 pre-checks passed; would restart the Deployment inventory (rolling, no downtime) (PATCH /apis/apps/v1/namespaces/incidentlens/deployments/inventory). Nothing was changed.

Audit trail:
  ...  proposed   remediator: ...
  ...  approved   Siddhi: ...
  ...  claimed    remediator: ...
  ...  dry_run    remediator: ...
```

## API

All of these are on incident-manager (`http://incident-manager:8004`, docs at `/docs`).
The GET endpoints need no token, like the rest of the incident API.

| Endpoint | Token | What it does |
|---|---|---|
| `POST /incidents/{id}/remediations` | remediator or approval | Propose (`action`, `target`, `reason`, `rca_id`, `actor`) |
| `GET /incidents/{id}/remediations` | – | That incident's remediations |
| `GET /remediations?status=&target=&limit=` | – | List (`status` may be repeated) |
| `GET /remediations/{id}` | – | One, with its audit trail |
| `POST /remediations/{id}/approve` | approval | `{"approver": "...", "comment": "..."}` |
| `POST /remediations/{id}/reject` | approval | Same body |
| `POST /remediations/{id}/claim` | remediator | `approved` → `running` (atomic) |
| `POST /remediations/{id}/result` | remediator | `{"outcome": "succeeded"/"failed"/"refused"/"dry_run", "summary", "details"}` |

Errors: `401` missing or wrong token (also: the remediator's token on approve, or the approval
token on claim) · `404` unknown id · `409` wrong state (already decided, expired, incident resolved, duplicate) ·
`422` not on the allowlist or invalid input · `503` tokens not configured or identical.

The remediator also serves `GET /actions` (port 8006), which lists the allowlist and the cause → action mapping.

## Metrics

| Metric | Labels | Meaning |
|---|---|---|
| `incident_remediations_total` (incident-manager) | `status` | Remediations entering each status |
| `remediator_proposals_total` | `result` | Automatic proposals: proposed, duplicate, failed |
| `remediator_runs_total` | `action`, `outcome` | Approved remediations handled (incl. `dry_run`, `refused`, `lost`) |
| `remediator_recovery_seconds` | `action` | Time from the action to a healthy workload (C4b) |
| `remediator_rounds_total` | `result` | Loop rounds: ok or error |
| `remediator_last_round_timestamp_seconds` | – | When the loop last finished a round |
| `remediator_discord_notifications_total` | `result` | Discord messages: sent, failed, disabled (no webhook) |

## Permissions

Since C4b-1 the remediator *could* change something, so each kind of change has two
independent guards. Each would stop a mistake even if the other one, or the remediator's
code, were wrong.

| Action | Guard 1: who may send it | Guard 2: what it may contain |
|---|---|---|
| `restart_deployment` | Kubernetes Role: `patch` on the Deployments `orders`, `payments`, `inventory` only (`resourceNames`) | **Admission policy** `incidentlens-remediator-restart-only`: the API server rejects every change by the remediator's ServiceAccount except the pod template's `restartedAt` annotation |
| `sync_app` | Argo CD account `remediator`: `get` and `sync` on `incidentlens/orders`, `payments`, `inventory` only, and **disabled** outside approved live tests | Argo CD's sync applies the app's Git source; the account can't change an app's source, settings or anything else. The Kubernetes Role on Applications stays `get` |

The complete set of the remediator's permissions:

| Where | Resource | Names | Verbs |
|---|---|---|---|
| Kubernetes, `incidentlens` | `apps/deployments` | orders, payments, inventory | `get`, `patch` (narrowed by the policy) |
| Kubernetes, `incidentlens` | `pods` | (all: names are random) | `list` |
| Kubernetes, `argocd` | `argoproj.io/applications` | orders, payments, inventory | `get` |
| Argo CD | `applications` | incidentlens/orders, payments, inventory | `get`, `sync` (account disabled by default) |

Nothing else: no Secrets, exec, create, delete, scale, no other Deployment or app, no
cluster-wide access. `scripts/ci/check-remediation-rbac.py` checks all of this (and that the
investigator stays read-only) on every pull request ([ci-cd.md](ci-cd.md)).

Why `get` as well as `sync`: Argo CD (v3.6) checks `get` on an app before it checks `sync`.
With `sync` alone, every sync was refused (found in the C4b-1 live test). `get` reveals nothing
new: the remediator's Kubernetes Role can already read these three Applications.

What `sync` also allows in Argo CD, and why it is acceptable (checked in C4b-1, see
[Verified](#verified-c4b-1-2026-12-10)):
- **Rollback** to an earlier deployed version uses the `sync` permission too. Argo CD refuses
  a rollback while auto-sync is on, which it is for all three apps (only a drill pauses it).
- A sync request can name a **Git revision**. Since Argo CD Helm revision 6,
  `application.sync.requireOverridePrivilegeForRevisionSync: "true"` means a sync to anything
  other than the app's own target (`main`) also needs the `override` permission. Admins have
  it; the remediator doesn't. Before that, a dry-run sync to an older commit was accepted
  (C4b-1 test). The remediator always sends `main` (code, tested). CI checks the setting.
- These would need a stolen token *and* an enabled account; the account is disabled except
  during an approved live test.

### The Argo CD account: disabled by default

Argo CD always lets an account create API tokens **for itself**; no RBAC line can prevent it.
So a stolen token could make a new token with no expiry, and deleting the original token
wouldn't stop it. The answer is to keep the account **disabled**: Argo CD then rejects every
token of the account, including the ones it made itself.

- In Git: `accounts.remediator.enabled: "false"` (`deploy/argocd/argocd-values.yaml`). CI fails
  if it is anything else. The preflight reports **FAIL** while the account is enabled.
- For an approved live test, enable it only around the test. `-During` disables it again
  afterwards in every case (success, error, Ctrl+C):

```powershell
./scripts/remediation/argocd-account.ps1 -Status
./scripts/remediation/argocd-account.ps1 -During { <the approved test> }
./scripts/remediation/argocd-account.ps1 -Disable      # by hand, e.g. after a closed window
```

- `remediate.ps1 -EmergencyStop` also disables it; `-ResumeRemediator` doesn't re-enable it.
- Enable and disable change one key of the ConfigMap `argocd-cm` by hand. The next
  `helm upgrade` of Argo CD puts back the value from Git (`"false"`).

### The admission policy

File: `deploy/policies/remediator-restart-only.yaml`. A `ValidatingAdmissionPolicy` (Kubernetes
1.30+; the cluster runs 1.37) is a rule written in CEL that the API server itself evaluates,
after RBAC, before anything is stored.

- It applies only to requests from `system:serviceaccount:incidentlens:remediator`.
- `failurePolicy: Fail`: if the policy can't be evaluated, the request is rejected.
- The binding's action is `Deny`, not just a warning.

It allows an UPDATE of the orders, payments or inventory Deployment in `incidentlens` only if
everything stays the same except the pod template's `kubectl.kubernetes.io/restartedAt`
annotation. That means the pod spec, replicas, selector, rollout settings, the template's labels,
the other template annotations, and the Deployment's own labels and annotations. It denies
every CREATE, DELETE, `scale` and `status` request.

Like `deploy/argocd/project.yaml`, it is a cluster-wide object. The AppProject forbids Argo CD
from creating those, so apply it by hand, once per cluster, **before** the Role gets `patch`:

```powershell
kubectl --context kind-incidentlens apply -f deploy/policies/remediator-restart-only.yaml
```

Because nothing re-applies it automatically, the preflight checks it for **drift** (C5-2): it
asks the API server for a dry-run of this file (`kubectl apply --dry-run=server`, nothing is
saved) and compares the result with the live policy and binding. Any difference is a FAIL
(`Drift ... differs from Git`); the fix is the `apply` command above.

### The admission policy: tests

```powershell
./scripts/remediation/test-admission-policy.ps1
```

It sends 20 changes as the remediator's ServiceAccount, all with `--dry-run=server`: the API
server runs RBAC and the policy as for a real request, then stores **nothing**. Expected:
`RESULT: PASS - 20 of 20 as expected (3 allowed, 17 denied)`. A denial caused by an error inside
the policy counts as a failure. Results so far: [Verified (C4b-1)](#verified-c4b-1-2026-12-10).

## Emergency stop

If the remediator does something unexpected, or you just want it to stop:

```powershell
./scripts/remediation/remediate.ps1 -EmergencyStop
```

1. It pauses Argo CD for `incidentlens-root` and `remediator`. This comes first, because
   self-heal would otherwise scale the remediator back up within seconds.
2. It scales the remediator to **0 pods** and waits until the pod is gone. With no process,
   nothing can be claimed or executed. It also **disables the Argo CD account**, so every
   remediator token is rejected.
3. It lists approved remediations that haven't started. Withdraw each one with
   `-Reject <id> -Approver <name>`, so it can't run after a resume (rejecting also works on an
   approved remediation until the remediator claims it).

A remediation that is already `running` may still finish its single request, because there is
nothing to roll back halfway. Its result then shows up as usual.

Extra layers, if needed:
- Delete the Argo CD token (Settings → Accounts → remediator). (The account is already
  disabled by the stop.)
- Delete the Secret `remediator-token` and restart incident-manager. Claims are then refused (503).

Resume:

```powershell
./scripts/remediation/remediate.ps1 -ResumeRemediator
```

It refuses while an approved remediation is still waiting (use `-Force` to override). It
re-applies the root app, and Argo CD restores the remediator from Git within about a minute.
This also resumes any app that was paused for a drill. It does **not** enable the Argo CD
account again.

## Security

- **Least privilege, pinned by name, with a second guard for every write.** See
  [Permissions](#permissions). The Role in `argocd` comes from the chart's
  `rbac.otherNamespaces` ([helm.md](helm.md)).
- **Pods can't be pinned.** Their names are random, so a rule like "delete only orders pods" is
  impossible. That is why `restart_deployment` patches the Deployment instead of deleting pods.
- **Two tokens, two roles.** The approval token lives in no pod except incident-manager, which only
  compares it (in constant time). A compromised remediator can propose, but never approve.
- **No secrets in output.** Tokens are never logged or printed, and the Discord webhook URL is
  never logged. The HTTP client's own request log, which would print URLs, is switched off.
  Tests check that no token or webhook URL appears in reports, logs or Discord messages.
- **No AI in the execution path.** The remediator acts only on the fixed allowlist and pre-checks.
  It has no LLM client and doesn't use the investigator's code (a test checks both). The
  investigator stays read-only (CI checks its Role).
- **Discord failures never block remediation.** They are counted in
  `remediator_discord_notifications_total{result="failed"}`.

Check the permissions yourself, once the remediator is deployed:

```powershell
$sa = 'system:serviceaccount:incidentlens:remediator'
kubectl --context kind-incidentlens auth can-i get deployment/inventory -n incidentlens --as $sa    # yes
kubectl --context kind-incidentlens auth can-i get deployment/incident-manager -n incidentlens --as $sa  # no
kubectl --context kind-incidentlens auth can-i patch deployment/inventory -n incidentlens --as $sa  # yes (C4b-1; the policy narrows it)
kubectl --context kind-incidentlens auth can-i patch deployment/incident-manager -n incidentlens --as $sa  # no
kubectl --context kind-incidentlens auth can-i get secrets -n incidentlens --as $sa                 # no
kubectl --context kind-incidentlens auth can-i get applications.argoproj.io/orders -n argocd --as $sa  # yes
kubectl --context kind-incidentlens auth can-i patch applications.argoproj.io/orders -n argocd --as $sa  # no
```

## Verified in the cluster (2026-12-10)

An end-to-end test of C4a on the kind cluster, approved beforehand. Every approval was given
by a person with `remediate.ps1`.

**Before:**
- `REMEDIATION_MODE=dry-run`, both in the Deployment and in the live `GET /actions`.
- Roles: `get`/`list` only; no ClusterRoleBinding.
- `kubectl auth can-i` as the remediator:
  - yes: `get deployment/inventory`, `list pods`, `get applications/orders`;
  - no: `get deployment/incident-manager`, `patch deployment/inventory`, `delete pods`,
    `get secrets`, `get applications/incidentlens-root`, `patch applications/orders`.
- Recorded:
  - inventory: pod UID `6cfbabf8-…`, Deployment generation 42;
  - orders: generation 74;
  - both Argo CD apps: Synced, last operation and history length.

**Test incident** `2ee07587` (manual, inventory, sev4). It has no RCA, so nothing was proposed
automatically. It is now resolved and excluded from the statistics (`STATS_EXCLUSIONS`).

| # | Proposal | Approved → claimed → reported | Result |
|---|---|---|---|
| 1 | `restart_deployment` inventory | 15:46:11 → 15:46:16 → 15:46:17 | **`dry_run`**: 7/7 pre-checks passed. Would send `PATCH /apis/apps/v1/namespaces/incidentlens/deployments/inventory` (`application/merge-patch+json`) setting `spec.template.metadata.annotations["kubectl.kubernetes.io/restartedAt"]` |
| 2 | `sync_app` orders | 15:49:18 → 15:49:19 → 15:49:19 | **`refused`**: `app_out_of_sync` failed: "orders is Synced: nothing differs from Git, so a sync changes nothing". The other 6 checks passed |

**What was checked:**
- **Audit trail:** each remediation has exactly 4 rows (proposed → approved → claimed → result),
  with the right actors (`claude` proposed, `Siddhi` approved, `remediator` claimed and reported).
- **Incident timeline:** the same steps as `remediation` events.
- **Metrics:**
  - `incident_remediations_total`: proposed/approved/running 2, `dry_run` 1, `refused` 1;
  - `remediator_runs_total{restart_deployment,dry_run}` 1, `{sync_app,refused}` 1;
  - `remediator_discord_notifications_total{sent}` 2;
  - 0 failed loop rounds.
- **Discord:** a message per outcome, sent within about 1 s.
- **Nothing changed in the cluster:** after both tests, inventory had the same pod UID,
  generation 42, its old `restartedAt` value and 0 restarts. Orders: generation 74, same pod.
  Both Argo CD apps had the same last operation, revision and history. Snapshots before and
  after were identical.

**Fixed along the way:** `remediate.ps1` failed on its first write. PowerShell 7 refuses to send
a Bearer token to `http://` unless told otherwise, and the script then showed an empty error.
It now allows that for the port-forward (which only reaches `localhost`, and from there runs
inside kubectl's encrypted connection), and it prints the real error when there is no HTTP answer.
Also, `-List` printed an empty list as one blank entry (and would have merged several
entries into one): `Invoke-RestMethod` returns a JSON array as a single object, so the script
now unrolls it. Checked with `-List` (nothing waiting) and `-List -All` (#2 and #1).

## Verified (C4b-1, 2026-12-10)

**Before the merge:**
- **Kubernetes support:** v1.37.0 serves `admissionregistration.k8s.io/v1`
  `ValidatingAdmissionPolicy` and its binding. The policy type-checks with no warnings.
- **Admission policy:** tested with a temporary copy bound to a test user. That user was given
  admin RBAC, so only the policy decided. All requests used `--dry-run=server`.
  - Result: **20/20 as expected**. The 3 restart annotations (orders, payments, inventory) were
    allowed. These 17 were denied, each by the rule meant for it: image, image hidden in a
    restart patch, command, env, resources, replicas, pause, strategy, other template
    annotation, template label, Deployment label, Deployment annotation, a non-allowlisted
    Deployment, `scale`, delete, create, and a Deployment in another namespace.
  - The same image change made by an admin was accepted, which shows the policy only affects
    the remediator.
  - The first version had a bug: `request.subResource` doesn't exist for normal requests. It
    errored, and because the policy fails closed, it denied everything, including the restarts.
    The test script now counts a denial caused by an error as a failure.
- **Argo CD account** (Argo CD's own checker, `argocd admin settings rbac can`):
  - `sync` is **Yes** on incidentlens/orders, payments and inventory.
  - `sync` is **No** on the 7 other apps, on a look-alike name (`orders-evil`) and in another
    project.
  - **No** for the account on: get, update, delete, create, override, resource actions,
    fine-grained update/delete, logs and exec on orders; get and update on projects,
    repositories, clusters and applicationsets; accounts, certificates and gpgkeys.
  - The Argo CD settings were applied as revision 3. The render changed only in the account and
    permission lines, and all 10 apps stayed Synced.
- **CI checker:** passes on the real files. It rejected all 14 deliberately widened copies, including
  `update` or a 4th Deployment, `patch` on pods or Applications, Secrets, a token value in Git,
  `patch` for the investigator, a policy that fails open or only warns, a missing policy,
  an extra or wildcard Argo CD permission, a default Argo CD role, and an account that can log in.
- **Tests:** remediator 59 passed; incident-manager 3 new tests for withdrawing approvals.

**After the merge** (deploy `83103dc`, remediator 0.2.0, incident-manager 0.11.0):
- **Deploy:** all 10 apps Synced/Healthy in 28 s. The Argo CD controller had 0 restarts and
  peaked at 312 MiB of its 768 MiB limit.
- **RBAC** (`kubectl auth can-i` as the real ServiceAccount):
  - yes: `get` and `patch` on deployment/orders, payments and inventory; `list pods`;
    `get applications/orders`;
  - no: `patch` on incident-manager and investigator; `update`, `delete` and `create`
    on Deployments; `deployments/scale`; `delete pods`; `pods/exec`; Secrets in incidentlens and
    argocd; `patch applications/orders`; Deployments in monitoring.
- **Admission policy:** `test-admission-policy.ps1` as the real ServiceAccount passed
  **20/20**. The 3 restarts were accepted. The 12 changes to allowed Deployments were denied by
  the policy, and the other 5 (another Deployment or namespace, `scale`, delete, create) by RBAC.
- **Argo CD token:** the Secret turned out to hold the setup helper's own text, not a token.
  Copying the doc's code block had replaced the token on the clipboard, and the helper only
  checked the length; `/actions` still said `argocd_account_configured: true`. Nothing used it,
  because in dry-run the remediator never contacts Argo CD, and a send error would only have
  reported the exception's type name. Fixed in remediator 0.2.1: a token that is not a JWT is
  ignored with a warning that never contains the value, `/actions` and the preflight show
  `argocd_token_rejected`, and the helper is now defined before the token is copied.
- **Argo CD token, live** (from inside the remediator pod; status codes only, no token printed):
  - With the real token, every sync was refused (403), also on orders, payments and inventory:
    Argo CD v3.6 checks `get` before `sync`. Everything that should be denied was denied.
  - **An account can always create a token for itself** (Argo CD allows it; RBAC can't stop
    it). The test token asked for 60 s and has expired, but the start of it (header and claims,
    not the signature) was printed in the session. Since then, tests never print response bodies.
  - Fix, applied as Argo CD Helm revision 5 (the live values matched `main` before, and the
    branch file after): `get` added on the three apps, and the account **disabled** by default
    ([The Argo CD account: disabled by default](#the-argo-cd-account-disabled-by-default)).
- **After revision 5, account disabled:** the existing token is rejected for get, sync and
  list, and so is creating a new token (401 "account remediator is disabled").
- **Account enabled for the test only** (`argocd-account.ps1 -During`, which disabled it again
  afterwards; `-Status` and the preflight confirmed it):
  - `get` and a dry-run sync (`main`) work on orders, payments and inventory, and listing apps
    shows exactly those three.
  - `get` and sync are denied (403) on the other 7 apps, and so is changing orders. Projects,
    repositories, clusters and ApplicationSets list empty.
  - **A sync can name another Git revision:** a dry-run sync of orders to the older commit
    `83103dc` was accepted. Nothing was applied: the apps stayed Synced at `7544e21` with the
    same images and deploy history. Fixed in revision 6 (below).
  - **Rollback:** RBAC allows it, but Argo CD refuses it while auto-sync is on ("rollback
    cannot be initiated when auto-sync is enabled"). The test asked for a history entry that
    doesn't exist, so nothing could be rolled back.
- **Revision 6** (`requireOverridePrivilegeForRevisionSync: "true"`; the account enabled only
  inside `-During`, and disabled again afterwards):
  - a dry-run sync to `main` is accepted on orders, payments and inventory (200);
  - a dry-run sync to the older commit `83103dc`, or to `HEAD`, is now **denied** (403
    "permission denied: applications, override, ..."), on all three apps;
  - the other apps stay denied, and `get` still works on the three;
  - nothing changed: the apps stayed Synced at `f251ed0` with the same images and history.
- **A new token can be created while the account is disabled** (needed after the token list
  was found empty; the token works only while the account is enabled). After revision 5 the old
  token still worked, which suggests a Helm upgrade keeps the tokens; the list was probably
  emptied when the expired test token was deleted in the UI.
- **Emergency stop**, with test incident `993b65c1` (manual, inventory, sev4) and proposal #3,
  `restart_deployment` on inventory:
  1. `-EmergencyStop`: the remediator went to 0 pods, auto-sync was turned off on
     `incidentlens-root` and `remediator`, and "No approved remediation is waiting" was shown.
  2. #3 was approved by a person at 17:41:34 and stayed **`approved`**, with no claim in its
     audit trail, for 8 minutes. That is more than 30 cycles of 15 s. Throughout, no
     remediator pod appeared, Argo CD didn't bring it back, and inventory kept generation 44 and
     the same pod.
  3. `-ResumeRemediator` **refused** while #3 was waiting ("1 approved remediation(s) would run
     as soon as the remediator is back") and changed nothing.
  4. #3 was withdrawn with `-Reject`. Its audit trail shows proposed → approved → rejected
     ("approval withdrawn by Siddhi"), never claimed.
  5. `-ResumeRemediator`: Argo CD restored the remediator from Git (1/1 ready, dry-run). #3 stayed
     `rejected`, and inventory was still at generation 44 with the same pod.
  6. The test incident was resolved and excluded from statistics (`STATS_EXCLUSIONS`).

## Verified (C4b-2, 2026-12-11)

Real execution, with `REMEDIATION_MODE: "execute"` only for these two approved tests. Each
proposal was approved by a person with `remediate.ps1 -Approve`.

### Test 1: inventory rolling restart

Test incident `c2ff2588` (manual, sev4, excluded from statistics), proposal **#4**,
`restart_deployment` on inventory. The Argo CD account stayed **disabled** throughout, and
Argo CD received no request from it.

| Time (UTC) | Step |
|---|---|
| 06:20:22 | Proposed (by `claude`, manual) |
| 06:24:22 | **Approved** by Siddhi |
| 06:24:23 | Claimed by the remediator (1 s later); 7/7 pre-checks passed |
| 06:24:23 | One PATCH: only `spec.template.metadata.annotations["kubectl.kubernetes.io/restartedAt"]`. Generation 48 → 49 |
| 06:24:23 → 06:24:34 | New pod started and became ready; only then was the old pod stopped |
| 06:24:38 | **Succeeded**: "recovered after 15.1 s" |
| 06:24:39 | Discord message sent |

- **Failed requests: 0 of 1,497.** A read-only probe sent 5 GET `/inventory` per second from
  06:20:32 to 06:25:32 (covering the whole restart). inventory's own metrics: 0 responses 5xx.
  So with this traffic, the restart caused no visible failure (the "possibly a few failed
  requests" in [the allowlist](#what-it-may-do-the-allowlist) did not happen).
- Pod `inventory-dd6fbfdcd-85664` was replaced by `inventory-7dfc4fb899-hkgqd` (new UID).
  Kubernetes' field ownership shows the annotation was written by the remediator's HTTP client
  (`python-httpx2`) and nothing else. (Since remediator 0.2.2 its writes carry
  `fieldManager=incidentlens-remediator`, so `kubectl get --show-managed-fields` names it.) Argo CD stayed Synced/Healthy: it keeps the restart.
- Audit trail (proposed → approved → claimed → succeeded) and the incident timeline match.
  Metrics: `remediator_runs_total{action="restart_deployment",outcome="succeeded"}` 1,
  recovery 15.1 s, 1 Discord message sent; no warning or error in the remediator's log.

### Test 2: orders bad-image drill, fixed by an approved sync

`chaos.ps1 -Scenario bad-image` at **T0 = 06:28:06**: Argo CD paused (root app and orders),
orders given the image `…:chaos-does-not-exist`. The new pod couldn't start; the old pod kept
serving (`/health` 200).

| Time (UTC) | Step |
|---|---|
| 06:28:06 | Fault injected (T0) |
| 06:29:20 | `IncidentLensImagePullFailure` active (firing after its `for:` delay) |
| 06:31:50 | Incident `9bb80d3e` opened ("orders: container image cannot be pulled") |
| 06:32:51 | RCA #12: **`bad_image`, 90 %** (evidence E1–E5) |
| 06:32:58 | **Automatic proposal #5**: `sync_app` on orders (by the remediator) |
| — | `argocd-account.ps1 -During { remediate.ps1 -Wait 5 }`: account enabled only for #5 |
| 06:38:16 | **Approved** by Siddhi |
| 06:38:17 | Claimed; 8/8 pre-checks passed (orders OutOfSync, no operation running, token configured) |
| 06:38:17 → 06:38:18 | `POST /api/v1/applications/orders/sync` (`revision: main`, `prune: false`, `dryRun: false`). Argo CD history entry 42, revision `e24d9b9`, **initiated by `remediator`** |
| 06:38:22 | **Succeeded**: "recovered after 5.0 s: … Argo CD Synced/Healthy" |
| — | Account disabled again by `-During` (`-Status`: disabled) |
| 06:39:01 | `chaos.ps1 -Action Stop`: Argo CD resumed for the root app and orders |

- Orders is back on the Git image `sha-2fa5b7d` (generation 82). The healthy pod
  `orders-d495c4c65-kvddj` was kept: the sync restored the old pod template, so Kubernetes only
  removed the stuck pod. No restart of orders was needed.
- Audit trail (proposed by the remediator from the RCA → approved → claimed → succeeded) and the
  incident timeline match. Discord messages for the proposal and the result.
- **Incident timing** (the drill incident is kept in the statistics, like earlier drills):
  - fault → alert firing 3 min 14 s (06:31:20; the alert waits 2 min before firing) → incident
    opened 30 s later → RCA 61 s later → automatic proposal 7 s later;
  - incident resolved at 06:38:50 (the alert condition cleared 28 s after the sync; recorded
    at 06:39:50 when both alerts had cleared). **MTTR 7 min 30 s**;
  - of that, **5 min 18 s was waiting for the human approval** (06:32:58 → 06:38:16).
    Approval → recovered took **6 s**. Approval is the slow step, and that is deliberate.

### After the tests

- The Argo CD account was enabled only inside `-During` for #5 (and for a 3-second read-only
  token check before the drill); it was disabled after each (`-Status`, preflight).
- PR #41 returned to `dry-run` and makes CI refuse `execute` again. Verified after the merge
  (2026-12-11): the deployed remediator runs with `REMEDIATION_MODE=dry-run`, `/actions`
  reports dry-run, the Argo CD account is disabled (`argocd-account.ps1 -Status`), the
  preflight passes, and CI fails on a copy of the values file set to `execute`.
- Afterwards (C5, decision D4) the Argo CD token was **revoked** in the UI and the Secret
  `remediator-argocd-token` deleted (its value never displayed). `/actions` now shows
  `argocd_account_configured: false`, and the preflight reports the Secret as *absent on
  purpose*. A future approved live test needs a new token
  ([The Argo CD token](#the-argo-cd-token-c4b-for-sync_app)), deleted again afterwards.

## C4b: switching on execution

Approved decisions (2026-12-10):
- `sync_app` goes through a dedicated Argo CD account with `get` + `sync` on the three apps
  only (`get` added after the C4b-1 live test), **disabled** except during approved live tests.
- `restart_deployment` is guarded by an admission policy.
- After the two live tests, the remediator goes **back to `dry-run`**: real execution doesn't
  stay switched on.

| Step | What | Status |
|---|---|---|
| C4b-1 | The permissions and their guards ([Permissions](#permissions)), the Argo CD API client, CI checks, emergency stop, withdrawing approvals. `REMEDIATION_MODE` stays `dry-run` | Done (this page) |
| C4b-2 Stage A | Open the execute window: `REMEDIATION_MODE: "execute"`, the CI guard only warns, `remediate.ps1 -Wait` | Done (PR #40) |
| Stage B: test 1 | Inventory rolling restart through an approved proposal. Argo CD account stays disabled | **Succeeded**: 15.1 s, 0 failed requests |
| Stage C: test 2 | Orders bad-image drill: the RCA proposes `sync_app`, a person approves, Argo CD restores the Git image. Account enabled only inside `argocd-account.ps1 -During { remediate.ps1 -Wait <id> }` | **Succeeded**: 5.0 s after the sync |
| Stage D: back to dry-run | `REMEDIATION_MODE: "dry-run"`, CI refuses `execute` again, verify that nothing can execute | This PR |

Approved for C4b-2 (2026-12-11): the window opens and closes through Git PRs (not by hand);
test 2 uses the automatic proposal from the RCA (a manual one only if none appears within
10 minutes); the test 1 incident is excluded from statistics, the test 2 drill incident is kept.

**While the window was open:** every action still needs a person's approval (approvals expire
after 15 min), with the same pre-checks, cooldown (10 min per target), hourly limit (5),
admission policy and Argo CD settings. Automatic proposals for a real incident wait for an
approval too. The preflight reports **FAIL** ("execution is not approved") on purpose: a
reminder that this is not the normal state. To stop at once: `remediate.ps1 -EmergencyStop`.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `503 Remediation is not configured` | A Secret is missing, incident-manager started before it existed, or both Secrets hold the same value | [Setup](#setup-once-per-cluster) (recreate one if they are equal), then restart incident-manager |
| `401` from `remediate.ps1` | The Secret was rotated, but incident-manager wasn't restarted | `kubectl ... rollout restart deployment incident-manager` |
| `404 Not Found` from `remediate.ps1` | The deployed incident-manager is older than 0.10.0 | Wait for the deploy (`scripts/gitops/wait-for-deploy.ps1`) |
| `409 ... not proposed` on approve | Already decided, or expired after 60 min | `-Show <id>`; propose again if it is still needed |
| Approved, but nothing happens | The remediator isn't running, or has no token | `kubectl ... logs deploy/remediator`; the approval expires after 15 min |
| `refused`: `app_out_of_sync` | The app is Synced: Git holds the bad change | Revert the commit in Git (a person's decision) |
| `refused`: `not_an_image_problem` | Restart proposed for a bad image | Fix the image (Git, or `sync_app` if the app is paused) |
| `refused`: `target_cooldown` | Another action on this target < 10 min ago | Wait, and find out why the first one didn't help |
| No automatic proposal | The RCA's cause has no known fix, the RCA is > 2 h old, the incident ended, or `AUTO_PROPOSE` is off | Propose manually, if it makes sense |
| `refused`: `argocd_account` | Execute mode, but no Argo CD token | [The Argo CD token](#the-argo-cd-token-c4b-for-sync_app) |
| `failed`: Argo CD API `HTTP 401` | The account is disabled (the normal state), or the token expired or was revoked | Outside an approved live test this is expected. Otherwise `argocd-account.ps1 -Status`; a new token: [The Argo CD token](#the-argo-cd-token-c4b-for-sync_app) |
| Preflight: `Argo CD account remediator is ENABLED` | Left enabled after a live test | `argocd-account.ps1 -Disable` |
| `failed`: Argo CD API `HTTP 403` | The account may not sync that app (only orders, payments, inventory) | Expected for anything else; check `policy.csv` in `argocd-values.yaml` |
| `failed`: Kubernetes API `HTTP 403` / `denied request` | The Role or the admission policy refused the request | Expected for anything except the restart annotation; `test-admission-policy.ps1` |
| Preflight: `admission policy ... is missing` | The cluster was rebuilt, or the policy was deleted | `kubectl ... apply -f deploy/policies/remediator-restart-only.yaml` |
| Remediator at 0 pods | An emergency stop is active | `remediate.ps1 -ResumeRemediator` |
| No Discord message | Secret `investigator-discord` missing, or Discord failed | `remediator_discord_notifications_total`; the remediation itself is unaffected |
