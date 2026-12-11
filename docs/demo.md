# The 15-minute demo

A script for showing IncidentLens end to end on the local kind cluster: a real fault goes in, and
the audience watches it become an alert, a Discord message, an incident, an evidence-backed RCA
report, a recovery and a postmortem draft. Nothing in it costs money: the AI second opinion is
the offline fake (`LLM_PROVIDER=fake`).

The fault is the **bad-image** drill ([chaos.md](chaos.md)): `orders` is given an image tag that
doesn't exist. It is the best one to show: its alert fires in about 3 minutes, the old pod keeps
serving (users notice nothing), and the investigation names the cause with 80–90 % confidence.

## Concepts in plain English

| Term | Meaning |
|---|---|
| **Preflight** | A checklist run before take-off. `scripts/demo/preflight.ps1` checks the whole system in ~20 s and only reads, so it is safe to run at any time |
| **Drill** | A planned, reversible fault, injected on purpose to see that detection and response work |
| **T0** | The moment the fault was injected. Detection and recovery times are measured from it |
| **Steady state** | What "normal" looks like: all pods ready, no IncidentLens alert firing, no incident open |

## Before the demo

**The day before:** start Docker Desktop and leave the PC on for a while. A PC that just woke up
from sleep shows a few WARN lines for ~10 minutes (see [If the preflight is not green](#if-the-preflight-is-not-green)).

**30 minutes before:**

```powershell
cd "$HOME\IncidentLens"
git pull                                   # the newest scripts and docs
./scripts/demo/preflight.ps1               # read-only; ~20 s
```

Expected: about 30 lines, each `PASS`, ending in `RESULT: PASS - all 30 checks passed. Ready for the demo.`
`RESULT: WARN` can still be demoed: read the WARN lines. `RESULT: FAIL` means fix that first.

**Open these, one terminal each** (they keep running; stop them with Ctrl+C afterwards):

```powershell
kubectl --context kind-incidentlens -n monitoring port-forward svc/monitoring-grafana 3000:80        # http://localhost:3000
kubectl --context kind-incidentlens -n argocd port-forward svc/argocd-server 8080:80                 # http://localhost:8080
kubectl --context kind-incidentlens -n incidentlens port-forward svc/incident-manager 8004:8004       # the incident API
```

Then, in browser tabs: Grafana's **IncidentLens: Service Overview** and **IncidentLens: SLOs and
error budgets** dashboards (logins: [observability.md](observability.md#grafana-login),
[gitops.md](gitops.md#open-the-argo-cd-ui)), Argo CD's application list, and the Discord channel.

In the terminal you will present from, set these once:

```powershell
$base = 'http://localhost:8004'
$pod  = kubectl --context kind-incidentlens -n incidentlens get pod -l app.kubernetes.io/name=investigator -o jsonpath='{.items[0].metadata.name}'
```

## Timeline

| Time | Step | Show |
|---|---|---|
| 0:00 | [1. The system](#1-the-system-000) | Preflight output, Argo CD tiles |
| 2:00 | [2. Break it](#2-break-it-200) | `chaos.ps1 -Action Start`, T0 |
| 2:30 | [3. While Prometheus waits](#3-while-prometheus-waits-230) | Grafana, a log line in Loki, a trace in Tempo, GitOps |
| ~5:30 | [4. Detection](#4-detection-530) | Alert, Discord message, incident |
| 7:00 | [5. Investigation](#5-investigation-700) | Automatic RCA in Discord; the report: rules + fake AI second opinion |
| 9:00 | [6. A human decides](#6-a-human-decides-900) | Acknowledge, note, recover |
| 11:00 | [7. Recovery](#7-recovery-1100) | Alert clears, incident auto-resolves |
| 12:30 | [8. Learning](#8-learning-1230) | Postmortem draft, statistics |
| 14:00 | [9. Wrap-up](#9-wrap-up-1400) | What is real, what comes next |

If the alert is slower than usual, stretch step 3; nothing later depends on the clock.

### 1. The system (0:00)

Show the last preflight output and the Argo CD tiles (11 apps, all **Synced** and **Healthy**).

> *Say:* five Python services run on Kubernetes: three business services (orders, payments,
> inventory) and two SRE services: incident-manager records incidents, the investigator analyses
> them. Everything is deployed from Git by Argo CD; Prometheus, Loki and Tempo collect metrics,
> logs and traces. The preflight just checked all of it, read-only.

### 2. Break it (2:00)

```powershell
./scripts/chaos/chaos.ps1 -Scenario bad-image -Action Start
```

Expected:

```
Argo CD paused: incidentlens-root and orders
Fault injected: image ghcr.io/siddhiayare03/incidentlens-orders:chaos-does-not-exist on deployment/orders

T0 = 14:02:10 UTC
Expected: The new orders pod cannot pull its image; the old pod keeps serving. IncidentLensImagePullFailure after ~3 min.
```

> *Say:* this simulates a bad deployment, the most common cause of real outages. Argo CD is
> paused for `orders` first; otherwise it would repair the fault within seconds (self-healing).

```powershell
kubectl --context kind-incidentlens -n incidentlens get pods -l app.kubernetes.io/name=orders
```

Expected: the old pod `1/1 Running`, a new one `0/1 ErrImagePull` or `ImagePullBackOff`.

### 3. While Prometheus waits (2:30)

The alert has a `for: 2m` delay so that a single slow pull doesn't wake anyone up. Use the time:

- **Grafana, Service Overview:** orders still answers requests (the old pod serves), errors at 0.
  *Users notice nothing yet; this is why we alert on the cause too, not only on symptoms.*
- **Grafana → Explore → Loki:** `{app="orders"} | json | level="INFO"`: structured logs, one
  JSON line per request, with the trace id.
- **Grafana → Explore → Tempo:** search service `orders`, open a trace: the request and its
  PostgreSQL query, with timings.
- **Argo CD:** the `orders` tile is **OutOfSync** (paused): the cluster differs from Git, and
  Argo CD shows the exact difference (**Diff**).

### 4. Detection (~5:30)

Prometheus fires `IncidentLensImagePullFailure` about 3 minutes after T0. Within seconds:

- **Discord:** a 🔴 FIRING message with the summary and a link to the
  [runbook](runbooks/incidentlens-image-pull-failure.md).
- **The incident:**

```powershell
$inc = (Invoke-RestMethod "$base/incidents?status=open&service=orders").items[0]
$inc | Format-List id, title, severity, status, source, detected_at
```

Expected: `severity sev4` (`ImagePullFailure` is a *risk* alert: the old pod still serves, so
users are not affected yet), `status open`,
`source alertmanager`.

> *Say:* the alert became an incident automatically. A second alert for the same service would
> attach to this incident instead of opening a new one (deduplication), and a resent alert
> changes nothing.

### 5. Investigation (7:00)

Nobody starts it. About 30–60 s after the incident opened, the investigator has investigated it
by itself ([5.4](investigator.md#automatic-investigation-54)): a **🔎 Automatic RCA** message
appears in Discord under the alert. Read the stored report:

```powershell
$rca = Invoke-RestMethod "$base/incidents/$($inc.id)/rca"
$rca.summary
"method: $($rca.method)   trigger: $($rca.report.trigger)   agreement: $($rca.report.agreement)"
$rca.report.root_cause | Format-List cause, confidence, triggered_by, supporting
"ruled out: $($rca.report.ruled_out.cause -join ', ')"
```

Expected: `Probable root cause: bad_image ...` at 80–90 %,
`method: rules-v1+llm-fake   trigger: auto   agreement: agree`, the evidence ids behind the
cause, and the causes that were checked and ruled out. (A 404 means it hasn't run yet: wait
30 s and ask again.)

To show that it also works on request, investigate again by hand (this adds a newer report,
`trigger: manual`, and posts nothing to Discord):

```powershell
kubectl --context kind-incidentlens -n incidentlens exec $pod -- python -c "import httpx2; print(httpx2.post('http://localhost:8005/investigations', json={'incident_id': '$($inc.id)'}, timeout=60).text)" > rca.json
(Get-Content rca.json | ConvertFrom-Json).summary
```

> *Say:* nobody asked: the investigator noticed the new incident, collected evidence from
> Kubernetes (events, pod status), Prometheus, Loki and Tempo, then checked every known cause
> against it. Each claim cites evidence by id.
> An AI second opinion runs next to the rules, here the free offline fake. Every AI claim must
> cite real evidence or it is removed, and the rules' answer stays the official one. The
> investigator only reads: it cannot change anything in the cluster.

### 6. A human decides (9:00)

```powershell
Invoke-RestMethod -Method Patch "$base/incidents/$($inc.id)" -ContentType 'application/json' -Body '{"status":"acknowledged","actor":"demo"}' | Select-Object status
Invoke-RestMethod -Method Post "$base/incidents/$($inc.id)/notes" -ContentType 'application/json' -Body '{"message":"RCA: bad image tag. Rolling back to the Git version.","actor":"demo"}' | Out-Null
./scripts/chaos/chaos.ps1 -Scenario bad-image -Action Stop
```

Expected: `acknowledged`, then the Stop output ending when the orders rollout is complete.

> *Say:* the remediation is a person's decision, never the AI's. Here the fix is to return to
> what Git says: resuming Argo CD redeploys the good image.

### 7. Recovery (11:00)

Within 1–3 minutes the alert clears: a ✅ RESOLVED message in Discord, and incident-manager
auto-resolves the incident once all its alerts have cleared:

```powershell
(Invoke-RestMethod "$base/incidents/$($inc.id)").events | Format-Table at, kind, message, actor
```

Expected timeline: `created`, `alert_firing`, `rca_attached` (actor `investigator`; a second
one if you re-ran it by hand),
`status_changed` (acknowledged, actor `demo`), `note`, `alert_resolved`,
`status_changed Auto-resolved: all alerts cleared`. Argo CD shows all 11 apps Synced again.

### 8. Learning (12:30)

Set the real start time (T0) on the incident, which makes time-to-detect meaningful, and print
the drill report:

```powershell
./scripts/chaos/chaos.ps1 -Action Report
```

Then the postmortem draft, pre-filled from the incident, its timeline and the RCA report:

```powershell
Invoke-WebRequest "$base/incidents/$($inc.id)/postmortem" -OutFile postmortem-draft.md
code postmortem-draft.md
```

And the long-run numbers:

```powershell
$s = Invoke-RestMethod "$base/incidents/stats?days=30"
$s.mttr; $s.excluded | Format-Table title, scope, reason
```

> *Say:* the median and p90 time to recover are shown next to the mean, because one long
> incident pulls a mean up. Test incidents, and one whose timestamps were wrong, are left out of
> the statistics on purpose. The exclusions are listed with a reason, and the records themselves
> are never changed ([incident-manager.md](incident-manager.md#excluding-incidents-from-the-statistics)).

The **SLOs and error budgets** dashboard shows the same: the "Time to resolve" panel with median,
p90 and mean.

### 9. Wrap-up (14:00)

> *Say:* what you saw is real, not a mock-up: a real fault, real alerts, a real database, a
> report stored with the incident. What it doesn't do yet is listed below.

## Cleanup

`chaos.ps1 -Action Stop` already undid the fault. Check, then tidy up:

```powershell
./scripts/demo/preflight.ps1        # back to PASS (the alert may take a few minutes to clear)
Remove-Item rca.json, postmortem-draft.md -ErrorAction SilentlyContinue   # rca.json exists only after a manual re-run
```

Stop the three port-forwards with Ctrl+C. The demo incident stays in the history like any real
one. Close it once the postmortem is done (`PATCH ... {"status":"closed"}`); if it was only a
rehearsal, add its id to `STATS_EXCLUSIONS` with scope `all`
([how](incident-manager.md#excluding-incidents-from-the-statistics)).

If the demo was interrupted before step 6, **always run Stop**: it resumes Argo CD. A paused app
silently stops receiving deployments.

```powershell
./scripts/chaos/chaos.ps1 -Scenario bad-image -Action Stop
```

## If the preflight is not green

| Line | Cause | Fix |
|---|---|---|
| `Argo CD ... Unknown` with `lookup github.com ... no such host` | Argo CD can't reach GitHub (network, or the PC just woke up). The running services are fine | Wait; it retries every ~2 minutes. Check your internet connection |
| `Argo CD ... not at <sha> yet` | A deploy is still on its way | `./scripts/gitops/wait-for-deploy.ps1 -Refresh` ([gitops.md](gitops.md#verify-a-deployment)) |
| `pending: PrometheusMissingRuleEvaluations` | The PC slept, so Prometheus skipped rule evaluations | Nothing to fix: clears ~5 minutes after waking up |
| `pending: CPUThrottlingHigh, IncidentLensCPUThrottling` | Pods restarted (a deploy): a Python service uses more than its CPU limit while it starts | Nothing to fix: gone 1–2 minutes later |
| `alerts firing: IncidentLens...` | A real problem, or a drill not stopped | Follow the alert's runbook; `chaos.ps1 -Scenario <name> -Action Stop` if a drill is running |
| `still open/acknowledged` | An incident from an earlier drill | Look at it; resolve it if the problem is gone (`PATCH ... {"status":"resolved"}`) |
| `Loki`/`Tempo`: no logs or traces | The traffic generator isn't running | `kubectl --context kind-incidentlens -n incidentlens get deploy traffic-generator` |
| `Secrets ... missing` | A new cluster | Create them as in the guides: [notifications.md](notifications.md), [incident-manager.md](incident-manager.md#create-the-webhook-token-once-per-cluster), [investigator.md](investigator.md#create-the-rca-token-once-per-cluster), [database.md](database.md), [observability.md](observability.md#1-create-the-namespace-and-the-grafana-admin-password) |
| `Drift ... ValidatingAdmissionPolicy... differs from Git` | The remediator's admission policy was changed by hand (it is applied by hand, not by Argo CD) | `kubectl --context kind-incidentlens apply -f deploy/policies/remediator-restart-only.yaml` ([remediation.md](remediation.md#the-admission-policy)) |
| `Drift ... Argo CD Helm values differ from Git (<keys>)` | Argo CD's settings were changed by hand, or a branch with new settings was applied but not merged | Find out which side is right before any `helm upgrade` ([gitops.md](gitops.md#1-argo-cd)) |
| `Drift ... not compared` (WARN) | `helm` or Python with PyYAML is missing on this PC | `pip install pyyaml`; the other checks are unaffected |
| `Secrets ... remediator-argocd-token exists, but should only exist during an approved live test` | The Argo CD token Secret was recreated | Delete it after the approved test; the account must stay disabled ([remediation.md](remediation.md#the-argo-cd-token-c4b-for-sync_app)) |
| `investigator ... LLM_PROVIDER=anthropic` | Paid AI configured | Not allowed for the demo: set it back to `fake` in `deploy/helm/values/investigator.yaml` |
| `FAIL` on every line | The cluster isn't running | Start Docker Desktop and wait until `kubectl --context kind-incidentlens get nodes` answers |

**Plan B:** if `orders` can't be used, the **oom** drill shows the same flow on `payments`
(`-Scenario oom`; the incident opens after ~4 minutes; RCA `oom` 90 %).

## Known limitations and future improvements

Said openly in the demo; each is a deliberate choice, not an oversight.

| Area | Today | Next |
|---|---|---|
| Service calls | orders, payments and inventory don't call each other: each has its own API and database usage | Orders calling payments and inventory would show failures spreading between services, and traces across services. Not added: it changes every SLO baseline, chaos result and load-test number measured so far, and the demo should stay stable |
| AI | The AI second opinion is the offline fake; the rules decide | A real model (Claude) is built in but off; enabling it costs money and needs approval (5.3 Stage B) |
| Automation | Every new incident is investigated automatically, and the summary is posted to Discord (5.4) | Re-investigating when new alerts join an incident |
| Remediation | A person fixes the problem | Allowlisted actions with approval, audit log and recovery check (Phase 6) |
| Evaluation | Scored on 11 drills and incidents by hand ([investigator.md](investigator.md#measured-2026-12-09-kind-cluster)) | A labelled evaluation set with accuracy and false-positive rates (Phase 6) |
| Network | Every pod in `incidentlens` refuses incoming connections except the ones listed in [network.md](network.md) (C5-3). Outgoing traffic is not restricted | Egress rules (e.g. only Discord and the monitoring tools may be reached) |
| Cloud | Runs on a single-node kind cluster on one PC | Terraform for AWS was planned and is postponed (cost) |
