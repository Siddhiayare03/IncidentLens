# Runbooks

A **runbook** is the page you open when an alert fires: exact steps to confirm the problem, find the cause, fix it safely and check that it worked. Every IncidentLens alert links to its runbook (the `runbook` annotation, shown in Discord as "Runbook: …").

Runbooks are written for someone tired, in a hurry, and new to the system. So: commands to copy, what you should see, and no guessing.

## How to respond to any incident

Follow these steps for every alert; the specific runbook (table below) replaces step 4.

**1. Set up (one terminal each, leave them running).** Grafana and incident-manager:

```powershell
kubectl --context kind-incidentlens -n monitoring port-forward svc/monitoring-grafana 3000:80
kubectl --context kind-incidentlens -n incidentlens port-forward svc/incident-manager 8004:8004
```

**2. Find the incident and acknowledge it.** Alertmanager has already opened it in incident-manager (within ~15 s of the alert). Acknowledging says "someone is on it" and stops the MTTA clock:

```powershell
$svc = "orders"     # the service in the alert
$inc = (Invoke-RestMethod "http://localhost:8004/incidents?service=$svc&status=open").items[0]
$inc | Select-Object id, title, severity, started_at
Invoke-RestMethod -Method Patch "http://localhost:8004/incidents/$($inc.id)" -ContentType "application/json" -Body '{"status": "acknowledged", "actor": "<your name>"}'
```

Expected: the incident comes back with `status : acknowledged`. If `items` is empty, look under `status=acknowledged` (someone else took it) or check the webhook ([incidentlens-incident-webhook-failing.md](incidentlens-incident-webhook-failing.md)).

**3. Look at the whole picture.** Grafana http://localhost:3000 → **IncidentLens: Service Overview**, select the service. The **Alerts** row shows everything firing; one problem often fires several alerts (the incident has them all: `$inc` → `GET /incidents/$($inc.id)` → `alerts`).

**4. Follow the specific runbook** for the alert (table below). Each has the same sections: *Meaning, Impact, Triage, Causes, Mitigate, Verify, Escalate*.

**5. Write down what you find and do, as you go.** Notes go into the incident's timeline, which becomes the postmortem timeline:

```powershell
Invoke-RestMethod -Method Post "http://localhost:8004/incidents/$($inc.id)/notes" -ContentType "application/json" -Body '{"message": "Rolled back orders to sha-60157fe", "actor": "<your name>"}'
```

**6. Mitigate first, investigate later.** Restore service with the smallest safe step (often a rollback), then find the root cause. Users care that it works again, not why it broke.

**7. Recovery.** When the alerts clear, incident-manager resolves the incident by itself (`resolved_at` = when the last alert ended). Check: `Invoke-RestMethod "http://localhost:8004/incidents/$($inc.id)" | Select-Object status, resolved_at`.

**8. Postmortem** for every sev1/sev2 incident (and any incident you learned from): [postmortems/README.md](../postmortems/README.md). Then close the incident: `-Body '{"status": "closed", "actor": "<your name>"}'`.

## Rules for fixing things

- **GitOps: the cluster follows Git.** Argo CD's *self-heal* undoes every manual `kubectl` change within seconds. A real fix is a Git change (usually reverting the deploy commit: [gitops.md, Roll back](../gitops.md#roll-back)). For a temporary manual fix, **pause the app first** ([gitops.md, Pause an app](../gitops.md#pause-an-app-drills-incidents)) and resume it afterwards.
- **Only safe, reversible actions** from the *Mitigate* sections: roll back, restart a pod, scale up, raise a limit through Git. Never delete a PersistentVolumeClaim, the `postgres-0` pod's data, or a Secret during an incident.
- **Always `--context kind-incidentlens`.** Your kubeconfig also has other clusters.
- Phase 6 will turn the *Mitigate* steps of these runbooks into the allowlisted actions IncidentLens may run itself, after human approval.

## Runbooks

| Alert | Severity | Runbook |
|---|---|---|
| IncidentLensServiceDown | critical | [incidentlens-service-down.md](incidentlens-service-down.md) |
| IncidentLensNoAvailablePods | critical | [incidentlens-no-available-pods.md](incidentlens-no-available-pods.md) |
| IncidentLensHighErrorRate | critical | [incidentlens-high-error-rate.md](incidentlens-high-error-rate.md) |
| IncidentLensHighLatency | warning | [incidentlens-high-latency.md](incidentlens-high-latency.md) |
| IncidentLensImagePullFailure | critical | [incidentlens-image-pull-failure.md](incidentlens-image-pull-failure.md) |
| IncidentLensRolloutStuck | warning | [incidentlens-rollout-stuck.md](incidentlens-rollout-stuck.md) |
| IncidentLensContainerRestarting | warning | [incidentlens-container-restarting.md](incidentlens-container-restarting.md) |
| IncidentLensOOMKilled | warning | [incidentlens-oom-killed.md](incidentlens-oom-killed.md) |
| IncidentLensMemoryNearLimit | warning | [incidentlens-memory-near-limit.md](incidentlens-memory-near-limit.md) |
| IncidentLensCPUThrottling | warning | [incidentlens-cpu-throttling.md](incidentlens-cpu-throttling.md) |
| IncidentLensIncidentWebhookFailing | warning | [incidentlens-incident-webhook-failing.md](incidentlens-incident-webhook-failing.md) |
| IncidentLensPostgresDown | critical | [incidentlens-postgres-down.md](incidentlens-postgres-down.md) |
| IncidentLensPostgresConnectionsHigh | warning | [incidentlens-postgres-connections-high.md](incidentlens-postgres-connections-high.md) |
| IncidentLensAvailabilityBudgetFastBurn / SlowBurn | critical / warning | [incidentlens-availability-budget-burn.md](incidentlens-availability-budget-burn.md) |
| IncidentLensLatencyBudgetFastBurn / SlowBurn | critical / warning | [incidentlens-latency-budget-burn.md](incidentlens-latency-budget-burn.md) |

What each alert measures, and how the rules are tested: [alerts.md](../alerts.md) and [slo.md](../slo.md#burn-rate-alerts).

## Commands used in many runbooks

```powershell
$svc = "orders"   # set once; the commands below use it
kubectl --context kind-incidentlens -n incidentlens get pods -l app.kubernetes.io/name=$svc           # status, restarts
kubectl --context kind-incidentlens -n incidentlens describe pod -l app.kubernetes.io/name=$svc       # state, Last State, probes, image
kubectl --context kind-incidentlens -n incidentlens get events --sort-by=.lastTimestamp | Select-String $svc   # WHY: pull errors, probe failures, OOM
kubectl --context kind-incidentlens -n incidentlens logs deploy/$svc --tail 50                         # recent log lines
kubectl --context kind-incidentlens -n incidentlens logs <pod> --previous                              # the crashed container's last run
kubectl --context kind-incidentlens -n argocd get applications                                         # what's deployed, synced?
git log --oneline -5 -- deploy/helm/values                                                             # recent deploys
```

`describe pod -l` (selecting pods by label) does **not** print the Events section; that is why the events have their own command. (Found in the [4.4 drill](../postmortems/2026-12-06-orders-bad-image.md).)

Grafana → **Explore**: logs `{namespace="incidentlens", app="<service>"}` (Loki), traces `{ resource.service.name = "<service>" }` (Tempo).

## Writing a new runbook

When you add an alert rule: copy one of these files, keep the same sections, set the rule's `runbook` annotation to `docs/runbooks/<file>.md`, and add a row to the table above. A runbook is good when someone who never saw the alert can follow it without asking anyone.
