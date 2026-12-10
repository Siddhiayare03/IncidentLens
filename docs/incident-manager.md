# Incident Manager

The **incident-manager** service is IncidentLens' **system of record** for incidents. An alert
comes and goes; an incident is the *record* that something went wrong:
- when it started,
- who acknowledged it,
- when it was resolved,
- everything that happened in between.

The service stores incidents in PostgreSQL ([docs/database.md](database.md)) and offers an API to
open, list, update and annotate them. Since Milestone 4.3, **Alertmanager opens and resolves
incidents automatically** through a webhook ([below](#alertmanager-webhook)), with deduplication,
severity classification and MTTD / MTTA / MTTR.

Since Milestone 4.4 it also writes a **postmortem draft** from an incident's record ([below](#postmortem-drafts)); the steps for handling each alert are in the [runbooks](runbooks/README.md).

Since 0.10.0 (C4) it also stores **remediations**: proposed fixes, a person's approval, and an append-only audit log ([below](#remediations)).

## Concepts in plain English

| Term | Meaning |
|---|---|
| **Incident** | An unplanned problem that hurts (or may hurt) users, tracked from start to finish. |
| **Severity** | How bad it is: `sev1` (worst) to `sev4`. Decides how urgently people respond. |
| **Status** | Where the incident is in its lifecycle: `open` → `acknowledged` → `resolved` → `closed`. |
| **Timeline** | The list of events (created, status changed, severity changed, notes). It is never edited, only added to, so the history is trustworthy for postmortems. |
| **ORM (SQLAlchemy)** | Lets Python code work with table rows as objects instead of writing SQL by hand. |
| **Migration (Alembic)** | A versioned script that creates or changes tables. Each runs exactly once per database. |

## Severity levels

| Severity | Meaning | Example |
|---|---|---|
| `sev1` | Critical: a core function is down for most users | Payments fail for everyone |
| `sev2` | Major: badly degraded, or down for some users | 20 % of orders fail |
| `sev3` | Minor: partial or slow, a workaround exists | Inventory P95 latency 2 s |
| `sev4` | Low: no real user impact yet | One pod restarting, others healthy |

## Status lifecycle

```
open ──► acknowledged ──► resolved ──► closed
  │                          ▲   │
  └──────────────────────────┘   └──► open   (reopen: the problem came back)
```

| Change | When | Sets |
|---|---|---|
| open → acknowledged | Someone is working on it | `acknowledged_at` |
| open / acknowledged → resolved | Users are no longer affected | `resolved_at` |
| resolved → closed | Follow-up done (postmortem, tickets). **Final** | `closed_at` |
| resolved → open | The problem came back | clears `resolved_at` |

Any other change returns **409 Conflict** with the allowed next statuses, and nothing is saved.
These timestamps are what MTTD (time to detect) and MTTR (time to recover) will be computed from in 4.3.

## API

Base address: `http://localhost:8004` (locally, or through port-forward). Interactive docs: `/docs`.

| Method and path | What it does | Success | Errors |
|---|---|---|---|
| `POST /incidents` | Open an incident | 201 + incident with timeline | 422 invalid input |
| `GET /incidents` | List, newest first. Filters: `status`, `service`, `severity`, `source` (`manual` / `alertmanager`); paging: `limit` (1–200, default 50), `offset` | 200 `{items, total, limit, offset}` | 422 |
| `GET /incidents/stats?days=7` | Counts by status, severity and source, plus MTTD / MTTA / MTTR ([below](#reliability-metrics-mttd-mtta-mttr)) | 200 | 422 |
| `GET /incidents/{id}` | One incident with its timeline and its alerts | 200 | 404, 422 (not a UUID) |
| `PATCH /incidents/{id}` | Change `status`, `severity` and/or `started_at` (correct when the problem really began) | 200 | 404, 409 not allowed, 422 |
| `POST /webhooks/alertmanager` | For Alertmanager only: alert notifications ([below](#alertmanager-webhook)). Needs `Authorization: Bearer <token>` | 200 + what was done per alert | 401, 422, 503 |
| `POST /incidents/{id}/notes` | Add a note to the timeline (allowed even when closed) | 201 + the event | 404, 422 |
| `GET /incidents/{id}/postmortem` | A postmortem draft in Markdown, pre-filled from the incident ([below](#postmortem-drafts)). Read-only | 200 `text/markdown` | 404, 422 |
| `POST /incidents/{id}/rca` | For the investigator only: store an RCA report ([below](#rca-reports)). Needs `Authorization: Bearer <RCA token>` | 201 + the stored report | 401, 404, 422 |
| `GET /incidents/{id}/rca` | The newest RCA report of the incident | 200 | 404 (no incident, or not investigated yet), 422 |
| `POST /incidents/{id}/remediations` | Propose a fix ([remediation.md](remediation.md#api)). Needs the remediator or the approval token | 201 + the remediation | 401, 404, 409, 422, 503 |
| `GET /incidents/{id}/remediations`, `GET /remediations`, `GET /remediations/{id}` | Remediations of an incident / all (filters `status`, `target`, `limit`) / one with its audit trail | 200 | 404, 422 |
| `POST /remediations/{id}/approve`, `/reject` | A person's decision. `reject` also withdraws an approval the remediator hasn't started (since 0.11.0). Needs the approval token | 200 | 401, 404, 409, 503 |
| `POST /remediations/{id}/claim`, `/result` | For the remediator only. Needs the remediator token | 200 | 401, 404, 409, 422, 503 |
| `GET /health` | Liveness: the process is up (does **not** check the database) | 200 | |
| `GET /ready` | Readiness: runs `SELECT 1` on the database | 200 | 503 database unreachable |
| `GET /metrics` | Prometheus metrics | 200 | |

Every write accepts an optional `actor` (who did it; default `"api"`), recorded in the timeline.
If the database is down, API calls answer **503** (try again later) rather than a generic 500.

### Try it (PowerShell)

Forward the port in one terminal:

```powershell
kubectl --context kind-incidentlens -n incidentlens port-forward svc/incident-manager 8004:8004
```

In a second terminal:

```powershell
$base = "http://localhost:8004"

# Open an incident. -ContentType tells the API the body is JSON.
$inc = Invoke-RestMethod -Method Post "$base/incidents" -ContentType "application/json" `
    -Body '{"title":"Payments slow","service":"payments","severity":"sev3","actor":"siddhi"}'
$inc.id

# Acknowledge it, add a note, resolve it:
Invoke-RestMethod -Method Patch "$base/incidents/$($inc.id)" -ContentType "application/json" -Body '{"status":"acknowledged","actor":"siddhi"}'
Invoke-RestMethod -Method Post  "$base/incidents/$($inc.id)/notes" -ContentType "application/json" -Body '{"message":"CPU limit too low, raised to 250m","actor":"siddhi"}'
Invoke-RestMethod -Method Patch "$base/incidents/$($inc.id)" -ContentType "application/json" -Body '{"status":"resolved","actor":"siddhi"}'

# The timeline:
(Invoke-RestMethod "$base/incidents/$($inc.id)").events | Format-Table id, at, kind, message, actor

# All open incidents for payments:
(Invoke-RestMethod "$base/incidents?status=open&service=payments").items
```

Expected timeline:

```
id kind           message                                      actor
-- ----           -------                                      -----
 1 created        Incident opened with severity sev3           siddhi
 2 status_changed Status changed from open to acknowledged     siddhi
 3 note           CPU limit too low, raised to 250m            siddhi
 4 status_changed Status changed from acknowledged to resolved siddhi
```

An invalid change, e.g. closing an incident that isn't resolved, makes `Invoke-RestMethod` throw an
error whose message is the 409 detail: `Cannot change status from 'open' to 'closed'. Allowed: acknowledged, resolved`.

## Alertmanager webhook

Every IncidentLens alert goes to Discord **and** to `POST /webhooks/alertmanager`
(see [notifications.md](notifications.md#how-it-works)). incident-manager turns alerts into incidents:

```
FIRING alert
  ├─ seen before (same fingerprint + start time)?        → duplicate: nothing changes
  ├─ an open/acknowledged incident for the same service?   → attached to it (correlation),
  │    after resolving its STALE alerts (not re-sent for 3 h; see below)
  ├─ that service's incident resolved < 30 min ago?        → reopened (flapping)
  └─ otherwise                                             → new incident (source = alertmanager)
  then: classify the alert; if it is worse than the incident, raise the incident's severity

RESOLVED alert
  └─ mark it resolved; when ALL the incident's alerts are resolved → auto-resolved
     (resolved_at = when the last alert ended; closing stays a human decision)
```

| Rule | Why |
|---|---|
| **One incident per service at a time** | One outage fires several alerts (ServiceDown, NoAvailablePods, HighErrorRate...). They are one problem, so one record, with all alerts attached as evidence for the investigation. |
| **The database enforces it** | A *partial unique index* on `dedup_key` (the service) covers only `open` / `acknowledged` incidents. If two notifications arrive at the same moment, the second insert fails, and the notification is processed again and attaches to the first. A test sends 8 at once: always exactly 1 incident. |
| **Idempotent** | Alertmanager re-sends every hour while an alert fires, and retries failures. Seen alerts change nothing, so re-sends are harmless. |
| **Reopen window (30 min, `REOPEN_WINDOW_MINUTES`)** | A problem that comes back right after recovery is the same incident ("flapping"), not a new one. After the window, or once closed, it's a new incident. |
| **Auto-resolve, never auto-close** | Recovery is a fact the alerts know. Closing means "follow-up done" (postmortem), which only a human can say. |
| **Stale alerts expire (3 h, `STALE_ALERT_HOURS`, since 0.7.0)** | Alertmanager re-sends a firing alert every hour. One not heard from for 3 hours lost its "resolved" notification, e.g. the cluster was shut down while it fired (Alertmanager keeps no state). When a new alert arrives for the service, such alerts are marked resolved at their last notification (`alert_resolved` event: "presumed resolved: no notification from Alertmanager for N h"), and the incident auto-resolves if nothing else fires. Found in the 4.6 chaos drills: a day-old incident had swallowed an unrelated new alert. |
| **Manual incidents don't absorb alerts** | Only incidents opened by Alertmanager are matched (`dedup_key` is empty on manual ones). |
| **Only IncidentLens alerts** | Built-in Kubernetes alerts are routed to `null`; they don't create incidents. |

Timeline entries made by the webhook have `actor = alertmanager`, e.g.:

```
created          Incident opened with severity sev2 (IncidentLensContainerRestarting is a degraded alert on tier-1 service payments)
alert_firing     IncidentLensContainerRestarting firing: payments keeps restarting
alert_firing     IncidentLensServiceDown firing: payments is down
severity_changed Severity changed from sev2 to sev1 (raised: IncidentLensServiceDown is an outage alert on tier-1 service payments)
alert_resolved   IncidentLensContainerRestarting resolved
alert_resolved   IncidentLensServiceDown resolved
status_changed   Auto-resolved: all alerts cleared
```

The response lists what happened to each alert: `created`, `attached`, `reopened`, `duplicate`,
`resolved`, `already_resolved`, or `resolved_unknown` (a resolve for an alert never seen, e.g. it
fired while incident-manager was down). The same counts are in the metric
`incident_webhook_alerts_total{action}`.

### Severity classification

A fixed rule in `app/classification.py`, with no AI. It is explainable, and it's the baseline the
AI is compared against in Phase 6. Two questions: what kind of problem is the alert about
(**category**), and how important is the service (**tier**)?

| Category | Alerts | Tier 1 (orders, payments, postgres) | Tier 2 (inventory, incident-manager, others) |
|---|---|---|---|
| **outage**: users can't use it | ServiceDown, NoAvailablePods, HighErrorRate, AvailabilityBudgetFastBurn, PostgresDown | **sev1** | sev2 |
| **degraded**: served, but badly | HighLatency, LatencyBudgetFastBurn, both SlowBurns, OOMKilled, ContainerRestarting | sev2 | sev3 |
| **risk**: no user impact yet | ImagePullFailure, MemoryNearLimit, CPUThrottling, IncidentWebhookFailing, PostgresConnectionsHigh | sev4 | sev4 |

- An alert that isn't in the table uses its `severity` label: `critical` → degraded, otherwise risk. A test fails if an alert rule in the repository is missing from the table, so new rules are classified on purpose.
- Tiers come from the `SERVICE_TIERS` setting (JSON; defaults in `app/config.py`). `postgres` is tier 1 since 4.5, because orders (tier 1) can't work without it.
- An incident's severity is its **worst** alert's. It goes **up** automatically when a worse alert joins, and never down: only a human lowers it (`PATCH`).

### Create the webhook token (once per cluster)

Alertmanager proves who it is with a bearer token. The same random value is stored in **two**
Secrets, one per namespace (a Secret can only be used inside its own namespace):

```powershell
function New-RandomPassword {
    $bytes = [byte[]]::new(24)
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    [Convert]::ToBase64String($bytes).Replace('+', 'x').Replace('/', 'y')
}
function New-WebhookToken {
    $token = New-RandomPassword
    foreach ($ns in "monitoring", "incidentlens") {
        kubectl --context kind-incidentlens -n $ns create secret generic incident-manager-webhook --from-literal=token=$token
    }
    Remove-Variable token
}
New-WebhookToken
```

Expected: `secret/incident-manager-webhook created` twice. Check both show `token: 32 bytes`:
`kubectl --context kind-incidentlens -n monitoring describe secret incident-manager-webhook` (and `-n incidentlens`).

- incident-manager reads it as `WEBHOOK_TOKEN` (required, at least 16 characters; `secretEnv` in its values file).
- Alertmanager reads it from the mounted file `/etc/alertmanager/secrets/incident-manager-webhook/token` (`credentials_file`); the token never appears in its configuration. Create the Secret **before** `helm upgrade` of the monitoring stack.
- The service compares tokens with `secrets.compare_digest`, which takes the same time however many characters match, so the token can't be guessed by timing responses.
- **Rotate:** delete both Secrets, run `New-WebhookToken` again, then restart both sides: `kubectl -n incidentlens rollout restart deployment/incident-manager` and `kubectl -n monitoring delete pod alertmanager-monitoring-kube-prometheus-alertmanager-0`.

### Try it with a test alert

`amtool` (inside the Alertmanager pod) can inject a fake alert. It goes through the real path,
so it also posts to Discord: that's why the summary says TEST.

```powershell
$p = "alertmanager-monitoring-kube-prometheus-alertmanager-0"
$start = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
$end = (Get-Date).ToUniversalTime().AddMinutes(30).ToString("yyyy-MM-ddTHH:mm:ssZ")
kubectl --context kind-incidentlens -n monitoring exec $p -c alertmanager -- amtool alert add --alertmanager.url=http://localhost:9093 `
    alertname=IncidentLensServiceDown service=payments severity=critical namespace=incidentlens `
    '--annotation=summary="TEST payments is down"' "--start=$start" "--end=$end"
```

About 10–20 s later the incident exists (`GET /incidents?source=alertmanager`). To resolve it, run
the same command with the **same** `--start` and `--end` set to now: about a minute later the
incident is auto-resolved. (amtool may print a warning about a "new parser": harmless.)

## Reliability metrics: MTTD, MTTA, MTTR

| Metric | From → to | Meaning |
|---|---|---|
| **MTTD** (mean time to detect) | `started_at` → `detected_at` | How long the problem existed before monitoring noticed |
| **MTTA** (mean time to acknowledge) | `detected_at` (or `created_at`) → `acknowledged_at` | How long until a human responded |
| **MTTR** (mean time to recover) | `started_at` → `resolved_at` | How long users were affected |

- `detected_at` = the earliest alert's start time (when Prometheus declared the problem).
- `started_at` = when the problem really began. For alert incidents it starts equal to `detected_at`, so **MTTD is 0 until someone corrects it**: Prometheus only fires after an alert's `for:` time, and doesn't say when the problem really began. Correct it when you find the real start (logs, deploy time): `PATCH /incidents/{id}` with `{"started_at": "..."}`; it must not be after `detected_at`. In Milestone 4.6 the chaos tests set it to the exact moment the fault was injected, which makes MTTD meaningful.
- `GET /incidents/stats?days=7` returns, for each, the count, mean, **median**, **p90** and max (since 0.9.0: median and p90), over incidents created in the last N days, plus counts by status, severity and source. Incidents listed in `STATS_EXCLUSIONS` are left out ([below](#excluding-incidents-from-the-statistics)); `?include_excluded=true` gives the raw numbers.
- **Why median and p90:** a mean is pulled up by one long incident. In the cluster, one incident whose resolve was lost overnight (22.8 h) made the 30-day MTTR mean 111 minutes while the typical incident recovered in under 10. The median says what is typical, p90 how bad the slow ones get. They are computed in PostgreSQL (`percentile_cont`), so they are exact.
- Prometheus: `incident_time_to_resolve_seconds{severity}` (histogram, observed whenever an incident is resolved) and `incidents_active{severity}` (open + acknowledged, read from the database at each scrape). The **IncidentLens: SLOs and error budgets** dashboard has an "Incidents" row with both plus the webhook actions; its "Time to resolve" panel shows the median, p90 and mean over 7 days (estimated from the histogram buckets, so less exact than the stats API).

```powershell
Invoke-RestMethod "http://localhost:8004/incidents/stats?days=7" | ConvertTo-Json -Depth 3
```

An example answer (shortened; the numbers are made up):

```json
{
  "days": 7, "total": 11, "include_excluded": false,
  "mttr": { "count": 10, "mean_seconds": 1446.2, "median_seconds": 450.0, "p90_seconds": 4998.0, "max_seconds": 6120.5 },
  "excluded": [
    { "id": "f742b83c-...", "title": "...", "scope": "timing", "reason": "DB-down drill 2026-12-07: ..." }
  ]
}
```

### Excluding incidents from the statistics

Some incidents would make the statistics lie: a test alert sent by hand, or a real incident whose
timestamps are wrong (its resolve was lost while the PC was off). They are **left out of the
statistics, never edited or deleted**: the history stays exactly as it happened, and the list of
exclusions, each with its reason, is reviewed in Git like any other change.

The list is the setting `STATS_EXCLUSIONS` (JSON), in `deploy/helm/values/incident-manager.yaml`:

```yaml
STATS_EXCLUSIONS: |
  {
    "03394f04-020a-40ef-95ca-d7df0a1ab368": {"scope": "all",    "reason": "TEST alerts sent to Alertmanager by hand ..."},
    "f742b83c-a062-41d9-83c1-9b211503c234": {"scope": "timing", "reason": "DB-down drill 2026-12-07: ... resolved by hand 22 h later"}
  }
```

| Scope | Meaning | Counted in totals / by status | In MTTD, MTTA, MTTR |
|---|---|---|---|
| `all` | Not a real incident (a test) | no | no |
| `timing` | A real incident, but its times are wrong | yes | no |

- **Visible, not hidden:** every stats answer lists the exclusions that fall in its window
  (`excluded`: id, title, scope, reason), so a reader always sees what was left out and why.
  `?include_excluded=true` returns the unfiltered numbers.
- **Validated at startup:** keys must be incident UUIDs, `scope` must be `all` or `timing`, and
  the `reason` must be 10–500 characters. A mistake would stop the new pod from starting (the old
  one keeps serving and the rollout waits) rather than silently count everything. CI catches it
  first: the test `test_the_deployed_exclusions_are_valid` reads the values file and validates the
  list exactly as the pod would.
- **Only the stats API.** The Prometheus histogram `incident_time_to_resolve_seconds` (and the
  dashboard panel built on it) is recorded at the moment an incident resolves and can't be
  filtered afterwards; that is why the panel shows the median and p90 too, which one long
  incident barely moves.
- **To add one:** append the incident's id, scope and reason in a pull request. After the merge,
  Argo CD rolls out incident-manager with the new list (an environment variable change restarts the pod).

## Postmortem drafts

`GET /incidents/{id}/postmortem` returns a Markdown document with the sections of
[postmortems/TEMPLATE.md](postmortems/TEMPLATE.md). It fills in everything the database knows:

| Filled in automatically | Left as `_TODO_` for a human |
|---|---|
| Service, severity, status, source | Summary, user impact, error budget used |
| Time to detect / acknowledge / recover for **this** incident | How it was detected, could it be sooner |
| The timeline: "problem began" plus every recorded event, with who did it | Root cause, with evidence (confirming the **probable** cause, if the investigator found one) |
| The alerts: category, severity, fired/ended, a link to each runbook | Contributing factors, what went well/poorly |
| The newest RCA report: probable root cause, confidence, the evidence lines it cites, what set it off, its runbook | |
| | Action items, lessons learned |

```powershell
Invoke-WebRequest "http://localhost:8004/incidents/<id>/postmortem" -OutFile docs\postmortems\2026-12-06-short-name.md
```

How to complete and review it: [postmortems/README.md](postmortems/README.md).

Design decisions:
- **Read-only and deterministic.** The same incident always gives the same draft (apart from the "generated on" time). Since 0.8.0 the root-cause section shows the newest RCA report, marked "Not confirmed by a person yet", and keeps a TODO to confirm or correct it; without a report the section is a plain TODO. Text from the report is escaped like all other text.
- **Drafts are not stored.** The finished postmortem lives in Git as Markdown, reviewed through a pull request like code, which is where engineers read and search them.
- **The timeline keeps the recorded order** (event ids). Re-sorting by time could swap two events written in the same request microseconds apart. Only the "problem began" row (`started_at`) is slotted in by time.
- **User text is escaped.** Titles, notes and actors come from people; a `|` or a line break would break a Markdown table, so they're neutralised.
- **Runbook links only for repository paths** (`docs/runbooks/x.md`), joined to `RUNBOOK_BASE_URL` (default: this repository on GitHub). Anything else in an alert's `runbook` annotation is shown as plain text, never as a link.
- **Warns when not resolved.** A draft of an open incident has no recovery time and an incomplete timeline; it says so at the top.
- **The template and the draft can't drift apart.** A test compares their `##` headings.

## RCA reports

Since 0.8.0 (Milestone 5.2). The investigator ([investigator.md](investigator.md)) analyses an
incident and sends its report here; incident-manager stores it with the incident.

- **Who may write:** only callers with the RCA token (`RCA_TOKEN`, from the Secret
  `investigator-rca-token`, created with `New-RcaToken` in investigator.md). It is a different
  token from the Alertmanager webhook's: the webhook's token can't store reports, and the RCA
  token can't send alerts (tests check both).
- **What is stored:** `method` (e.g. `rules-v1`), `conclusion` (`root_cause` or
  `inconclusive`), `root_cause` (e.g. `oom`), `title`, `confidence` (0–1), `summary`, and the
  whole structured `report` (hypotheses, evidence) as JSONB, at most 512 KiB.
  A report that is inconsistent (a `root_cause` conclusion without a cause, or the reverse) is
  rejected with 422.
- **Every report is kept**; `GET /incidents/{id}/rca` returns the newest. An incident can be
  investigated again, e.g. when more evidence has come in.
- **Advice, not action:** storing a report adds an `rca_attached` event to the timeline
  (`RCA (rules-v1): probable root cause oom (95% confidence)`, actor `investigator`) and
  changes nothing else: not the status, not the severity. People decide.
- **Metric:** `incident_rca_reports_total{conclusion}`.

```powershell
# The newest report of an incident, through the API server (no port-forward needed)
kubectl --context kind-incidentlens get --raw "/api/v1/namespaces/incidentlens/services/incident-manager:8004/proxy/incidents/<id>/rca"
```

## Remediations

Since 0.10.0 (C4). The full guide, including setup, is [remediation.md](remediation.md). What lives here:

- **Tables** (migration `0004`):
  - `remediations`: one row per proposed fix, with its status, who proposed and decided it,
    and the outcome (JSONB).
  - `remediation_audit`: one row per step.
- **Rules** (`app/remediations.py`):
  - The allowlist (`sync_app`, `restart_deployment` on orders, payments, inventory).
  - The lifecycle: `proposed → approved → running → succeeded | failed | refused | dry_run`,
    or `rejected` / `expired`. Since 0.11.0 (C4b) a person can also reject an `approved`
    remediation until it is claimed (audit: "approval withdrawn"), for the emergency stop.
  - Time limits (60 / 15 / 30 min, applied lazily before every read and decision).
  - Atomic claims (`SELECT ... FOR UPDATE`).
- **Two tokens:**
  - `REMEDIATOR_TOKEN`: propose, claim, report.
  - `APPROVAL_TOKEN`: approve, reject, propose by hand.
  - Both are optional. Without both, or if they are equal, the endpoints answer 503.
- **Database guarantees:**
  - A partial unique index allows only one active remediation per incident + action + target.
  - A trigger makes `remediation_audit` **append-only**: `UPDATE` and `DELETE` fail, even for the app.
  - Each step also adds a `remediation` event to the incident's timeline.
- **Metric:** `incident_remediations_total{status}`.

## Data model

```
incidents                                  incident_events (the timeline)
┌──────────────────────────────┐           ┌──────────────────────────────┐
│ id            UUID  PK       │ 1       * │ id           integer PK (1,2,3…)│
│ title, service, summary      │◄──────────│ incident_id  UUID FK (cascade) │
│ severity  sev1..sev4  CHECK  │           │ at           timestamptz      │
│ status    open..closed CHECK │           │ kind  created|status_changed| │
│ source  manual|alertmanager  │           │  severity_changed|note|       │
│ dedup_key (service; unique   │           │  alert_firing|alert_resolved| │
│   while open/acknowledged)   │           │  start_time_changed|          │
│                              │           │  rca_attached (5.2)|remediation│
│ started_at   (problem began) │           │ message, actor               │
│ detected_at  (alert fired)   │           └──────────────────────────────┘
│ created_at   (recorded)      │
│ acknowledged_at, resolved_at │           incident_alerts (4.3)
│ closed_at, updated_at        │ 1       * ┌──────────────────────────────┐
└──────────────────────────────┘◄──────────│ fingerprint + starts_at UNIQUE│
                                            │ alertname, status firing|resolved│
                                            │ category, severity (classified) │
                                            │ labels, annotations (JSONB)   │
                                            │ ends_at, last_seen_at         │
                                            └──────────────────────────────┘
                                            rca_reports (5.2), 1 incident : * reports
                                            ┌──────────────────────────────┐
                                            │ id integer PK, incident_id FK │
                                            │ created_at, method            │
                                            │ conclusion root_cause|        │
                                            │   inconclusive  CHECK         │
                                            │ root_cause, title             │
                                            │ confidence 0..1  CHECK        │
                                            │ summary, report (JSONB)       │
                                            └──────────────────────────────┘
                                            remediations (C4), 1 incident : * remediations
                                            ┌──────────────────────────────┐
                                            │ id integer PK, incident_id FK │
                                            │ action, target, status CHECK  │
                                            │ source auto|manual, reason    │
                                            │ rca_id FK, proposed_by/_at    │
                                            │ decided_by/_at, comment       │
                                            │ claimed_at, finished_at       │
                                            │ outcome_summary, outcome JSONB│
                                            │ one active per incident+action│
                                            │   +target (partial UNIQUE)    │
                                            └──────────────────────────────┘
                                            remediation_audit (C4): append-only
                                            (trigger), 1 remediation : * rows
```

Design decisions:
- **Times are `timestamptz` in UTC.** The API always returns times with a zone (`...Z`), and `started_at` must include one (`2026-12-06T10:00:00Z`). This avoids "which time zone was that?" mistakes during incidents.
- **`started_at` and `created_at` are separate:** the problem may start before anyone records it. The gap between them is the detection time (MTTD, in 4.3).
- **Status and severity are text with a `CHECK` constraint**, not a Postgres `ENUM`: the database rejects bad values even if a program bypasses the API, and adding a value later is a simple migration.
- **UUID ids:** they can't be guessed or counted, and can be created without asking the database.
- **API models (`app/models.py`) are separate from tables (`app/db_models.py`)**, so the API can stay stable when the tables change.

## Code layout

```
services/incident-manager/
├── app/
│   ├── main.py          FastAPI app; /health, /ready (checks the DB), /metrics; DB errors → 503
│   ├── config.py        Settings, including DATABASE_* (password required, kept secret)
│   ├── db.py            Engine (connection pool) and one session per request
│   ├── db_models.py     The tables (SQLAlchemy)
│   ├── models.py        API request/response shapes (Pydantic)
│   ├── incidents.py     Business rules: create, lifecycle, timeline, stats
│   ├── alert_ingest.py  Alerts → incidents: dedup, correlation, reopen, auto-resolve (4.3)
│   ├── classification.py  Severity rule: category × service tier (4.3)
│   ├── webhook.py       POST /webhooks/alertmanager (4.3)
│   ├── auth.py          Bearer token checks: webhook token, RCA token (5.2), remediation tokens (C4)
│   ├── remediations.py  Remediation rules: allowlist, lifecycle, time limits, audit (C4)
│   ├── remediation_routes.py  The remediation endpoints (C4)
│   ├── postmortem.py    Incident → Markdown postmortem draft (4.4), with the RCA report (5.2)
│   ├── routes.py        HTTP endpoints → incidents.py
│   ├── migrate.py       `python -m app.migrate`: wait for the DB, then apply migrations
│   └── metrics.py, middleware.py, logging_config.py, tracing.py   (same as the other services)
├── migrations/          Alembic: env.py + versions/0001_create_incidents.py … 0004_remediations.py
├── alembic.ini
└── tests/               pytest against a real PostgreSQL (testcontainers)
```

## Migrations

The tables are created and changed only by **Alembic** migration scripts in `migrations/versions/`.
The database remembers which ones it has (table `alembic_version`), so each runs once.

In Kubernetes, an **init container** runs `python -m app.migrate` before the app starts, on every pod start:
1. It waits until Postgres accepts connections (up to about 1 minute).
2. It runs `alembic upgrade head`. When the schema is already current, that does nothing.

See its log:

```powershell
kubectl --context kind-incidentlens -n incidentlens logs deploy/incident-manager -c migrations
# INFO [app.migrate] Connecting to postgres.incidentlens.svc:5432/incidents as incident_manager
# INFO [alembic.runtime.migration] Running upgrade  -> 0001, Create the incidents and incident_events tables.
# INFO [app.migrate] Database schema is up to date
```

Migration `0002` (Milestone 4.3) was the first change to a database with data in it: new columns
are nullable or have a default, and the CHECK constraint on event kinds was replaced. A test
upgrades a database that already holds incidents, inserts a row the way the *previous* code
version would (without `source`), and downgrades again.

Migration `0003` (Milestone 5.2) adds the `rca_reports` table and the `rca_attached` event
kind (the CHECK constraint is replaced, like in 0002). The 0.7.0 code works on the new schema,
so rolling back the app alone is safe. A test upgrades from 0002 with data in the database,
checks the new constraints, and downgrades again (removing `rca_attached` events first).

Migration `0004` (C4) adds `remediations` and `remediation_audit`, the `remediation` event
kind, and the append-only trigger (a small PL/pgSQL function). Its downgrade removes them
(and the `remediation` events first).

To change the schema:

1. Change `app/db_models.py`.
2. Add a migration (from `services/incident-manager`, with a local database running):
   `alembic revision -m "add fingerprint"`. Then write `upgrade()` and `downgrade()` in the new file.
3. Run the tests. `test_migrations_create_exactly_the_tables_the_code_expects` fails if the migrations and `db_models.py` don't match.

Rules for safe migrations: only add (columns, tables, indexes) in one release, and remove in a
later one. A pod running the old code must still work while the new pod starts.

## Run it on your PC

You need a local PostgreSQL. The quickest is a throwaway container (data is lost when it's removed):

```powershell
# 1. Start Postgres 19 with the same database and user names as in the cluster:
docker run -d --name incidents-db -p 5432:5432 -e POSTGRES_USER=incident_manager `
    -e POSTGRES_PASSWORD=local-dev-only -e POSTGRES_DB=incidents postgres:19.0-trixie

# 2. Settings: copy the example and set DATABASE_PASSWORD=local-dev-only in .env
cd services\incident-manager
Copy-Item .env.example .env
notepad .env

# 3. Install, create the tables, start the service:
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
python -m app.migrate
uvicorn app.main:app --port 8004 --reload
```

Open `http://localhost:8004/docs`. Stop: `Ctrl+C`, then `docker rm -f incidents-db`.

## Tests

```powershell
cd services\incident-manager
.\.venv\Scripts\python.exe -m pytest -v
```

The tests use a **real PostgreSQL**: [testcontainers](https://testcontainers.com/) starts a
throwaway `postgres:19.0-trixie` container for the run and removes it afterwards, on your PC and
in GitHub Actions. **Docker Desktop must be running.**
- The first run downloads the image.
- After that, the 244 tests take about 45 s.

They cover:
- every endpoint, filter and paging
- all valid and invalid status changes (409)
- 404 and 422 errors
- the timeline
- `/ready` and the API with the database down (503)
- the migrations matching the code, the database's own CHECK constraints, and 0001 → 0002 on existing data
- metrics and traces, including SQL spans
- the webhook: auth, payload validation, deduplication, correlation, severity raising, auto-resolve, reopen, idempotency, 8 simultaneous notifications
- severity classification, including that every alert rule in the repository is classified
- MTTD / MTTA / MTTR statistics (mean, median, p90), `started_at` corrections, and the exclusions (including a check of the list in the values file)
- postmortem drafts: every section filled or TODO, durations, timeline order, escaping of user text, safe runbook links, and the same headings as `docs/postmortems/TEMPLATE.md`
- RCA reports: token (missing, wrong, the webhook's), validation and size limit, newest wins, timeline event, metric, cascade delete, the postmortem's probable-cause section and escaping of report text, migration 0003
- remediations: the whole lifecycle, the allowlist, which token may do what (and 503 when unconfigured or equal), one claim only, duplicates, every time limit, the append-only trigger, the timeline events and the metric

Why not SQLite? It differs from Postgres in types, time zones and constraints, so tests could pass
on SQLite and fail in production.

## Observability

Nothing extra was needed, because the service uses the same building blocks as the other three:
- **Metrics:** the Service Overview dashboard, the SLO rules and the alerts (ServiceDown, error rate, latency...) include `incident-manager` automatically. Business metrics:
  - `incidents_created_total{severity}`
  - `incident_status_changes_total{status}`
  - `incident_rca_reports_total{conclusion}` (5.2)
  - `incident_remediations_total{status}` (C4)
- **Logs:** JSON lines in Loki, `{namespace="incidentlens", app="incident-manager"}`. Incident log lines carry `incident_id`.
- **Traces:** each request in Tempo contains one span per SQL query (`SELECT incidents`, `INSERT incidents`...), with the SQL text. This shows exactly where a slow request spent its time.

The traffic generator doesn't call incident-manager. Its SLO alerts stay quiet until it gets
real traffic (they need more than 0.05 requests per second).

## Security

- The database password comes from the Secret `postgres-credentials` (`secretEnv` in `deploy/helm/values/incident-manager.yaml`). It never appears in Git, the Deployment or logs.
- Least privilege: the `incident_manager` role owns only the `incidents` database; it is not a superuser.
- Only incident-manager pods can reach Postgres (NetworkPolicy).
- Input validation on every field: lengths, allowed values, a time zone on times, no future start times.
- The webhook requires a bearer token (Secret `incident-manager-webhook`), compared in constant time.
- Storing RCA reports requires a different bearer token (Secret `investigator-rca-token`), also compared in constant time. A report can't change an incident's status or severity.
- Remediations use two more tokens (Secrets `remediator-token` and `remediation-approval-token`). Only the approval token can approve, and it is in no other pod ([remediation.md](remediation.md#security)).
- **The rest of the API has no authentication yet:** it is reachable only inside the cluster (ClusterIP).

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Pod stuck in `Init:0/1` or `Init:Error` | The migration step can't reach the database. Check its log: `kubectl logs deploy/incident-manager -c migrations`. Then check `postgres-0` is Running ([database.md](database.md#troubleshooting)). |
| `CreateContainerConfigError` | The Secret `postgres-credentials` is missing. |
| Pod Running but `0/1` Ready | `/ready` fails: the database is down or the password is wrong. Look at the app log: `kubectl logs deploy/incident-manager`. |
| `password authentication failed` | The Secret changed after Postgres' first start: [database.md](database.md#change-a-password). |
| API answers 503 `Database unavailable` | Postgres is down or restarting. The service reconnects by itself when it's back. |
| Local: `ValidationError ... database_password` at start | Set `DATABASE_PASSWORD` in `.env` (copy `.env.example`). |
| Tests fail with `Error while fetching server API version` / Docker errors | Docker Desktop isn't running. Start it, then rerun pytest. |
| No incident appears for an alert | Is the alert an `IncidentLens…` one? Check incident-manager's log for `Alert ... ->` lines, and Alertmanager's: `kubectl -n monitoring logs alertmanager-monitoring-kube-prometheus-alertmanager-0 -c alertmanager \| Select-String webhook`. The **IncidentLensIncidentWebhookFailing** alert fires in Discord if deliveries keep failing ([runbook](runbooks/incidentlens-incident-webhook-failing.md)). |
| `Rejected webhook call: missing or wrong token` | The two `incident-manager-webhook` Secrets differ. Recreate both with `New-WebhookToken` and restart both sides ([above](#create-the-webhook-token-once-per-cluster)). |
| Pod `CreateContainerConfigError` after 4.3 | The Secret `incident-manager-webhook` is missing in `incidentlens`. |
| Alertmanager pod stuck in `ContainerCreating` | The Secret `incident-manager-webhook` is missing in `monitoring`. |
| A resolved alert didn't resolve the incident | Another alert of the same incident is still firing (all must clear), or the incident was already resolved by hand. `GET /incidents/{id}` lists each alert's status. |
| MTTD is always 0 | Expected until `started_at` is corrected ([above](#reliability-metrics-mttd-mtta-mttr)). |
| No SQL spans in traces | SQLAlchemy must stay on 2.0.x: `opentelemetry-instrumentation-sqlalchemy` 0.66b3 silently does nothing on 2.1 (see `requirements.txt`). |

## Measured (2026-12-06, test alerts through the real Alertmanager)

| Step | Result |
|---|---|
| Migration 0002 on the live database | Ran in the init container; the existing incident kept its data and became `source=manual` |
| ContainerRestarting (warning) fired for payments | Incident created about 15 s later, severity **sev2** (degraded, tier 1) |
| ServiceDown (critical) fired 20 s later | **Attached** to the same incident; severity raised **sev2 → sev1**, reason in the timeline |
| Both alerts resolved | Incident **auto-resolved** about 1 min later (Alertmanager's group interval); `resolved_at` = the alerts' end time, not the arrival time |
| ServiceDown fired again 1 min after recovery | The same incident **reopened** ("fired again 1 min after the incident was resolved"), 3 alerts attached; still 1 incident |
| Webhook deliveries | 5 sent by Alertmanager, 0 failed |
