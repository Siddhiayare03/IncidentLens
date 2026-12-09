# Investigator (Phase 5)

The investigator does the first part of an incident investigation for us. Given an incident,
it **collects the evidence** from every source we have (Kubernetes, metrics, logs, traces,
recent rollouts), **weighs possible causes** against it, and writes a **root cause analysis
(RCA) report** that names the probable cause, or says honestly that it can't.

- Code: [`services/investigator/`](../services/investigator/), port **8005**
- Deployed by: Argo CD, chart [`incidentlens-service`](../deploy/helm/incidentlens-service/) with
  [`values/investigator.yaml`](../deploy/helm/values/investigator.yaml)
- **Read-only towards the cluster.** It never changes a pod, a deployment or an incident's
  status. The one thing it writes is its report, to incident-manager (`POST /incidents/{id}/rca`).

Phase 5 is built in steps:

| Milestone | Adds | AI? |
|---|---|---|
| 5.1 | Evidence collectors and `POST /investigations/evidence` | No |
| **5.2** (this) | A LangGraph workflow: hypotheses from rules, checked against the evidence, an RCA report saved to the incident (`POST /investigations`) | No |
| 5.3 | Claude reasons over the same evidence (structured output, every claim cites evidence IDs) | Yes |
| 5.4 | Automatic investigation of every new incident, Discord summary, chaos drills as test cases | Yes |

## Concepts in plain English

| Term | Meaning |
|---|---|
| **RCA** | Root cause analysis: *why* did it break, not just *what* broke. |
| **Evidence** | One fact with its source, e.g. "payments was OOMKilled at 10:05 (exit code 137)". Each gets an ID (E1, E2…) so a report can cite it. |
| **Signal** | The collector's first judgement of a fact: `abnormal` (outside the usual range), `normal` (checked, nothing unusual — this rules causes *out*), `info` (context). |
| **Investigation window** | The time range looked at: from 30 minutes **before** the incident started (causes often come first: a rollout, a slow memory climb) until 10 minutes after it resolved, or now. At most 6 hours. |
| **ServiceAccount / Role** | The pod's identity for the Kubernetes API, and what it may do. The investigator's Role allows only `get` and `list`. |
| **Hypothesis** | A possible cause ("out of memory"), with the evidence for it and against it, and a confidence. |
| **Confidence** | How strongly the evidence points at a cause, from 0 to 1. Here it is simple arithmetic (below), not a probability. |
| **Inconclusive** | The report's honest answer when no cause is supported well enough. Better than a confident wrong answer: a wrong root cause sends people to fix the wrong thing. |
| **LangGraph** | A Python library for writing a workflow as a graph: steps (nodes) that share a state, and arrows (edges) between them, some of them conditional. |

## What it collects

| Source | Evidence (`kind`) | Abnormal when |
|---|---|---|
| incident-manager | `incident.summary`: title, severity, the alerts and their times | – (context) |
| Kubernetes | `k8s.workload`: pods wanted / ready / on the newest version, rollout conditions | fewer ready than wanted, rollout not finished or stuck |
| | `k8s.pods`: per container: waiting reason, restarts, last termination (OOMKilled, exit code) | `ImagePullBackOff`, `CrashLoopBackOff`, `CreateContainerConfigError`…; a restart inside the window |
| | `k8s.events`: the service's events in the window, grouped | any `Warning` event |
| | `k8s.rollouts`: the last versions (ReplicaSets), and **what changed** in every version created inside the window, compared with the version created just before it (image, environment, resources) | a new version created inside the window |
| Prometheus | `metric.scrape_up`, `request_rate`, `error_ratio`, `latency_p95`, `cpu_vs_limit`, `cpu_throttling`, `memory_vs_limit`, `restarts` | the same thresholds as the alert rules: 5xx > 5 %, P95 > 0.5 s, memory > 90 %, throttled > 50 %, a restart, traffic dropping to 0 |
| | `metric.postgres_up`, `postgres_connections` (for postgres, orders and incident-manager) | `pg_up` 0 or gone, connections > 80 % |
| Loki | `logs.errors`: error and warning lines, grouped by message template (IDs and numbers replaced) | any ERROR / CRITICAL / FATAL line |
| Tempo | `traces.problems`: failed or slow (> 500 ms) requests, the slowest with their trace IDs | any |

Metrics are not copied point by point: each keeps the **baseline** average, the **max (or
min) around the incident**, and the latest value. "Memory baseline 41 %, around the incident up
to 99 %" is what an engineer would look for in Grafana. The baseline ends **10 minutes before**
the incident start (`DETECTION_LEAD_MINUTES`): an alert-opened incident starts when the alert
*fired*, minutes after the problem began (its `for:` time), so the run-up, e.g. the memory
climb before an OOM kill, belongs to the problem, not to the baseline.

Every item has a `query`: the exact PromQL, LogQL, TraceQL or Kubernetes API path, so a person
can check it by hand.

### Design decisions

- **One failing source doesn't fail the investigation.** If Loki is down, the bundle has
  everything else plus `"errors": [{"collector": "loki", ...}]`. Missing evidence is reported,
  never hidden: a report must not say "no errors in the logs" when the logs couldn't be read.
- **The collectors run at the same time** (asyncio), so an investigation takes as long as the
  slowest source, ~1 second, not the sum.
- **Noise is filtered at the source:** 4xx access lines and "... not found" warnings are the
  client's mistakes (the traffic generator asks for a missing order on purpose); errors and
  warnings are separate Loki queries so warnings can never push errors out of Loki's line limit.
- **Dependencies:** orders and incident-manager store their data in PostgreSQL, so their
  investigations also look at postgres' metrics and logs (`DEPENDENCIES` in
  `app/collectors/base.py`).
- **A series that stops counts as down.** When the postgres pod restarts, its exporter goes
  with it: `pg_up` doesn't drop to 0, it has **no data** for a few minutes, and a gap is
  invisible in an average. `scrape_up` and `postgres_up` use `<query> or on () (0 * max(up))`:
  0 while Prometheus was scraping *other* targets, still a gap when Prometheus itself was off
  (cluster stopped, PC asleep). And 0 for the *whole* window means "never seen" (postgres had no
  exporter before 2026-12-07), which is `info`, not "down".
- **`/ready` doesn't check the sources:** if Prometheus is down the investigator still works
  (that source is reported missing); taking it out of service would hurt exactly during incidents.

## How an investigation works (5.2)

`POST /investigations {"incident_id": ...}` runs this graph (`app/graph.py`):

```text
START -> triage -> collect --+--> hypothesize --+--> verify --> decide --> report --> END
                             |                  |                 ^
                             +-- nothing -------+-- no rule ------+
                                 abnormal           fired
                                 and no alert
```

| Step | What it does |
|---|---|
| **triage** | Reads the incident; picks the causes worth checking for its service (the database ones only for services that use PostgreSQL) |
| **collect** | The 5.1 collectors: the numbered evidence bundle |
| **hypothesize** | Asks every rule: "did your cause leave its typical trace?" Each rule that says yes becomes a hypothesis |
| **verify** | For each hypothesis: which other evidence agrees, which contradicts it, which sources it needed but couldn't get. Computes the confidence. Also lists causes **ruled out** by evidence (e.g. "out of memory: no, memory stayed at 40 % [E9]") |
| **decide** | Picks the root cause, or decides the report is inconclusive (rules below) |
| **report** | Writes the report: conclusion, summary, root cause, contributing causes, alternatives, ruled-out causes, missing sources, and the whole evidence bundle so every `E` reference can be checked |

Then the route stores the report in incident-manager (`POST /incidents/{id}/rca`, with the
RCA token) and returns it with `"stored": true`. If storing fails, the investigation still
answers 200 with `"stored": false` and `store_error`: the report is not lost.

**Why a graph for plain rules?** In 5.3 an LLM step joins. With the steps already separate
nodes, that is one more node and an edge, not a rewrite, and the rules stay as the baseline the
LLM has to beat (Phase 6 measures both on the same incidents).

### The rule catalogue (`rules-v1`, `app/rules.py`)

| Cause | Tier | Fires on (trigger) | Agrees (support) | Against (contradict) |
|---|---|---|---|---|
| `bad_image` | mechanism | a container waiting `ImagePullBackOff`/`ErrImagePull`; pull-failure Warning events; the incident **opened** by `ImagePullFailure` | an image change in a rollout in the window; workload not ready | pods healthy (only while the incident is open) |
| `bad_config` | mechanism | a pod waiting `CreateContainerConfigError`; or an environment/resources change in the window **and** the new version failing (crash loop, workload not ready, `RolloutStuck`/`NoAvailablePods` alert) | error logs; workload not ready | workload and pods healthy (only while open) |
| `oom` | mechanism | a container OOMKilled in the window; the incident **opened** by `OOMKilled`; or memory > 90 % **and** restarts | memory, restarts | memory normal |
| `traffic_spike` | mechanism | requests at ≥ 3× the usual rate **and** ≥ 2 req/s | latency, CPU, errors | rate < 1.5× usual |
| `cpu_saturation` | mechanism | CPU > 90 % of the limit or throttled > 50 % | latency, the other CPU metric | both CPU metrics normal |
| `db_connections_exhausted` | mechanism | connections > 80 %; "too many clients" / "remaining connection slots" in any log | errors; workload or pods not ready | connections normal |
| `db_down` | mechanism | `pg_up` 0 or gone; for postgres itself, its scrape target gone | connection errors in logs; errors | `pg_up` normal |
| `dependency_unreachable` | mechanism | connection errors (refused, DNS, timeout) in **error-level** logs | errors; failed traces | – |
| `chaos_experiment` | change | a `CHAOS_*` setting changed in a rollout; `CHAOS EXPERIMENT ACTIVE` in the logs | any symptom | no symptom at all |
| `recent_change` | change | any other rollout in the window | any symptom | no symptom at all |

Each rule also lists the **alerts its cause raises** (e.g. `oom`: `OOMKilled`,
`ContainerRestarting`, `MemoryNearLimit`). One of the incident's alerts being on that list counts
as one more supporting item.

**Confidence:** `base` (0.50–0.70, how specific the trigger is) **+ 0.10** per supporting
item (at most 3) **− 0.25** per contradicting item, kept between 0.05 and 0.95. Then two caps:

- a source the rule depends on couldn't be read → at most **0.55**;
- the only evidence is the alert that opened the incident → at most **0.55** (the alert says
  what Prometheus saw; nothing else confirms it, e.g. the events were already deleted).

**Decision**, in this order:

1. A cause needs **0.60** to be named. If none has it → **inconclusive**, and the summary says
   why (nothing abnormal; no rule matches; the best candidate and its confidence; missing sources).
   Without both Kubernetes and Prometheus nothing is concluded at all.
2. A **mechanism** (*how* it failed) beats a **change** (*what set it off*). When both are found,
   the change is reported as **contributing**: "out of memory, set off by a chaos switch".
3. Among mechanisms, one that explains the **alert that opened the incident** comes first. An
   incident stays open while its alerts fire, so a long one collects alerts from later,
   unrelated problems (one incident on 2026-12-08 collected four drills); the first alert
   defines what the incident is about. For the same reason, only the opening alert can
   *trigger* a cause on its own: later alerts only support.
4. Then the highest confidence.

**Past vs present:** `k8s.pods` and `k8s.workload` are the state **now**. For a resolved
incident, "the pods are healthy now" is the recovery, not evidence against a cause, so it only
counts as a contradiction while the incident is still open.

### The report

```json
{
  "conclusion": "root_cause",
  "method": "rules-v1",
  "summary": "Probable root cause: The container runs out of memory (OOMKilled) (oom, confidence 95%; evidence E3, E9, E10, E1). Set off by: A chaos experiment switch is on.",
  "root_cause": {"cause": "oom", "confidence": 0.95, "triggered_by": ["E3"],
                 "supporting": ["E9", "E10", "E1"], "contradicting": [],
                 "explains_opening_alert": true, "runbook": "docs/runbooks/incidentlens-oom-killed.md"},
  "contributing": [{"cause": "chaos_experiment", "...": "..."}],
  "alternatives": [],
  "ruled_out": [{"cause": "traffic_spike", "evidence": ["E6"]}],
  "missing_sources": [],
  "evidence": [{"id": "E1", "...": "..."}],
  "stored": true
}
```

## Security

| Rule | How |
|---|---|
| Read-only towards the cluster | The Role allows `get`, `list` on pods, events, deployments, replicasets, statefulsets; nothing else. Collecting sends only `GET`; the one write is the report to incident-manager (tests check both) |
| A token for the one write | incident-manager accepts reports only with the RCA token (its own, not the Alertmanager webhook's). It can store a report and nothing else: no status changes |
| No LLM, no data leaving | 5.2 uses no AI. `LANGSMITH_TRACING=false` (Dockerfile and values) keeps LangGraph from sending runs to LangSmith, a hosted service |
| One namespace | A Role (namespaced), not a ClusterRole: it can't see `monitoring`, `argocd` or `kube-system` |
| No secrets | Secrets, ConfigMaps, `pods/log` and `pods/exec` are not in the Role. Environment variables with secret-looking names (`PASSWORD`, `TOKEN`, `KEY`…) are shown as `<hidden>` in the rollout diff, and values from Secrets are never read |
| Token only where needed | The chart now gives pods **no** API token by default (`automountServiceAccountToken: false`); only the investigator turns it on. The token is re-read on every request, because Kubernetes rotates it |

Check the permissions yourself (expected: `yes`, then `no`, `no`, `no`):

```powershell
$sa = 'system:serviceaccount:incidentlens:investigator'
kubectl --context kind-incidentlens auth can-i list pods -n incidentlens --as $sa
kubectl --context kind-incidentlens auth can-i get secrets -n incidentlens --as $sa
kubectl --context kind-incidentlens auth can-i delete pods -n incidentlens --as $sa
kubectl --context kind-incidentlens auth can-i list pods -n monitoring --as $sa
```

## Create the RCA token (once per cluster)

The investigator proves to incident-manager that it may store reports with a bearer token.
Both run in the `incidentlens` namespace, so **one** Secret serves both: incident-manager reads
it as `RCA_TOKEN` (required: it won't start without it), the investigator sends it.

```powershell
function New-RcaToken {
    $bytes = [byte[]]::new(24)
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $token = [Convert]::ToBase64String($bytes).Replace('+', 'x').Replace('/', 'y')
    kubectl --context kind-incidentlens -n incidentlens create secret generic investigator-rca-token --from-literal=token=$token
    Remove-Variable token
}
New-RcaToken
```

Expected: `secret/investigator-rca-token created`. Check it shows `token: 32 bytes` (the value
itself is never printed): `kubectl --context kind-incidentlens -n incidentlens describe secret investigator-rca-token`.

- Create it **before** the 0.8.0 incident-manager is deployed. Without it, new pods stay in
  `CreateContainerConfigError`; the old pod keeps serving (rolling update), and the rollout
  continues by itself once the Secret exists.
- **Rotate:** delete the Secret, run `New-RcaToken`, then restart both:
  `kubectl --context kind-incidentlens -n incidentlens rollout restart deployment/incident-manager deployment/investigator`.

## Use it

There is no Service port-forward needed for a quick look: ask from inside the pod.

```powershell
# Investigate an incident: evidence, hypotheses, the RCA report (stored in incident-manager)
$id = '<incident id>'
$pod = kubectl --context kind-incidentlens -n incidentlens get pod -l app.kubernetes.io/name=investigator -o jsonpath='{.items[0].metadata.name}'
kubectl --context kind-incidentlens -n incidentlens exec $pod -- python -c "import httpx2; print(httpx2.post('http://localhost:8005/investigations', json={'incident_id': '$id'}, timeout=60).text)" > rca.json
$rca = Get-Content rca.json | ConvertFrom-Json
$rca.summary; "stored: $($rca.stored)"

# The stored report, later (newest one), and the postmortem draft that now includes it
kubectl --context kind-incidentlens get --raw "/api/v1/namespaces/incidentlens/services/incident-manager:8004/proxy/incidents/$id/rca"
kubectl --context kind-incidentlens get --raw "/api/v1/namespaces/incidentlens/services/incident-manager:8004/proxy/incidents/$id/postmortem"
```

Expected: one summary line starting `Probable root cause: ...` or `Inconclusive: ...`, then
`stored: True`.

Only the evidence, without the analysis (5.1):

```powershell
# 1. Pick an incident (the newest first)
kubectl --context kind-incidentlens get --raw '/api/v1/namespaces/incidentlens/services/incident-manager:8004/proxy/incidents?limit=5'

# 2. Collect its evidence (replace the ID)
$id = '<incident id>'
$pod = kubectl --context kind-incidentlens -n incidentlens get pod -l app.kubernetes.io/name=investigator -o jsonpath='{.items[0].metadata.name}'
kubectl --context kind-incidentlens -n incidentlens exec $pod -- python -c "import httpx2; print(httpx2.post('http://localhost:8005/investigations/evidence', json={'incident_id': '$id'}, timeout=60).text)" > evidence.json

# 3. Read the one-line summaries
(Get-Content evidence.json | ConvertFrom-Json).evidence | ForEach-Object { "$($_.id) [$($_.signal)] $($_.summary)" }
```

Or with a port-forward and the API docs: `kubectl --context kind-incidentlens -n incidentlens port-forward svc/investigator 8005:8005`,
then open http://localhost:8005/docs → `POST /investigations` → *Try it out*.

| Answer | Meaning |
|---|---|
| 200 | The report (`POST /investigations`) or the evidence bundle (`.../evidence`). Sources that failed are under `errors`; `stored: false` + `store_error` if incident-manager didn't take the report |
| 404 | incident-manager has no incident with this ID |
| 422 | The ID is not a UUID |
| 502 | incident-manager could not be reached (without the incident there is nothing to investigate) |

### Run it on your PC

```powershell
cd services\investigator
python -m venv .venv; .\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
pytest                                   # 128 tests, no cluster needed (a fake world answers)
copy .env.example .env                   # points every source at localhost

# In separate windows:
kubectl --context kind-incidentlens proxy                                  # Kubernetes API on :8001
kubectl --context kind-incidentlens -n incidentlens port-forward svc/incident-manager 8004:8004
kubectl --context kind-incidentlens -n monitoring port-forward svc/monitoring-kube-prometheus-prometheus 9090:9090
kubectl --context kind-incidentlens -n monitoring port-forward svc/loki 3100:3100
kubectl --context kind-incidentlens -n monitoring port-forward svc/tempo 3200:3200

uvicorn app.main:app --port 8005 --reload
```

Without `RCA_TOKEN` in your `.env`, investigations run but reports are not stored (`stored: false`).

`kubectl proxy` uses **your** (admin) credentials, not the investigator's Role: run locally,
the code could read more than in the cluster. The code only ever sends `GET` requests.

## Metrics

| Metric | Meaning |
|---|---|
| `investigator_collector_duration_seconds{collector}` | How long each source took |
| `investigator_collector_errors_total{collector}` | Sources that could not be read: investigations running with missing evidence |
| `investigator_evidence_items_total{collector, signal}` | Evidence collected, by judgement |
| `investigator_investigations_total{conclusion}` | Finished investigations: `root_cause` or `inconclusive` |
| `investigator_investigation_duration_seconds` | One whole investigation, from the incident to the report |
| `investigator_report_store_failures_total` | Reports incident-manager didn't accept (token, or incident-manager down) |

Plus the usual `http_requests_total` / `http_request_duration_seconds`, logs in Loki and traces in Tempo.

## Measured (2026-12-09, kind cluster)

**Drill `bad-image` on orders** ([chaos.md](chaos.md)), investigated while the incident was open:
17 evidence items in **1.0 s**, no source errors. The cause is in the evidence four times over:

| ID | Signal | Evidence |
|---|---|---|
| E2 | abnormal | `Deployment orders: 1 unavailable. Image: ...incidentlens-orders:chaos-does-not-exist` |
| E3 | abnormal | `orders-587d945d68-l9zd7/orders waiting: ImagePullBackOff` |
| E4 | abnormal | Warning events: `Failed ... Error: ImagePullBackOff` (13x), `Failed to pull image ... NotFound` (5x) |
| E5 | abnormal | `New version (revision 44) created at 06:41:15Z ... Changed: orders: image ...:sha-f302cdc -> ...:chaos-does-not-exist` |
| E8–E14 | normal | Latency, errors, CPU, memory, restarts and the database all normal: the old pod kept serving |

It also found real but **unrelated** facts: the cluster had been started 20 minutes earlier, so
the old pod's restart (exit code 255), the migration step's DNS warnings during start-up and 3
slow requests are in the window too. Separating the cause from such noise is the job of the
verification step in 5.2: evidence alone is not a diagnosis.

**An older incident** (the 2026-12-08 orders incident that collected the bad-config, load-test
and database drills): 18 items, no errors; it showed the load test's CPU saturation (99 %
throttled, P95 2.4 s), the full database (95 % of connections, `FATAL: remaining connection
slots are reserved` in postgres' logs) and the rollouts, each with its time.

**Limitation:** `k8s.workload` and `k8s.pods` are the state **now**. Investigated after recovery,
they show a healthy service; the events and rollout history still show what happened. So
investigate while the incident is open (5.4 does it automatically when an incident opens).

### The rules on eight real incidents (2026-12-09, before deploying 5.2)

Run from a PC against the cluster's real history (port-forwards, report not stored), for every
past incident whose cause we know from the drill logs. The first four are the incidents used
while writing the rules; the other four were run after.

| Incident | Known cause | `rules-v1` says | Confidence | Time |
|---|---|---|---|---|
| orders, 12-09 | bad image (drill) | `bad_image`, set off by a rollout | 80 % | 0.5 s |
| orders, 12-08 (+ load test, full DB) | bad config (drill) | `bad_config` | 80 % | 0.2 s |
| postgres, 12-08 | DB connections (drill) | `db_connections_exhausted` | 75 % | 0.1 s |
| payments, 12-08 (+ errors, OOM, CPU drills) | latency switch (drill) | `chaos_experiment` | 85 % | 0.1 s |
| postgres, 12-07 | postgres restarted | `db_down` | 75 % | 0.1 s |
| orders, 12-07 | database down | `db_down` | 95 % | 0.2 s |
| incident-manager, 12-07 | database down (readiness checks it) | `db_down`, set off by a rollout | 75 % | 0.1 s |
| orders, 12-06 | bad image (drill) | **inconclusive**, best candidate `bad_image` 55 % | – | 0.1 s |

The last one is the right answer for what is left: after three days the Kubernetes events are
gone (deleted after an hour) and the bad ReplicaSet was pruned, so only the alert remains, and
an alert alone is not confirmation. This is not yet a fair accuracy figure: the rules were
improved while looking at these incidents. The drills after deployment (below) and Phase 6's
evaluation are the real test.

What the first run (before the fixes) got wrong, and the fixes:

| Wrong answer | Why | Fix |
|---|---|---|
| bad image → "dependency unreachable" | The migration step's DNS *warnings* at cluster start were read as connection failures | `dependency_unreachable` only counts **error-level** logs |
| bad image: "no rollout during the incident" | The collector compared only the newest version; later deploys (the fix, CI) had pushed the bad one down | Every version created in the window is compared with the one created before it |
| bad config → "traffic spike" | The same incident also held a load test's latency alerts | The cause of the **opening** alert comes first |
| latency → "out of memory" | A later `OOMKilled` alert (another drill) joined the incident and triggered `oom` by itself | Only the opening alert can trigger a cause alone |
| orders 12-07 → "traffic spike" | 0.11 → 0.35 req/s is "3×", but it's background noise | A spike also needs ≥ 2 req/s; overload alerts are latency, not errors (measured in 4.7) |
| postgres 12-07 → inconclusive | `pg_up` had a gap, not a 0 | Gaps count as down while Prometheus was scraping (above) |
| bad image 12-06 → "database down" | The gap-fill turned "no exporter yet" into "down for the whole window" | 0 for the whole window is "never seen" (`info`) |

### Drills after deployment (2026-12-09, investigator 0.2.0 in the cluster)

Three chaos drills ([chaos.md](chaos.md)), each investigated with `POST /investigations` a few
seconds after incident-manager opened the incident, while it was still open. Reports stored.

| Drill | Incident opened (after T0) | Deployed `rules-v1` | Time | After the baseline fix |
|---|---|---|---|---|
| `bad-image` (orders) | 3m23s | **`bad_image` 90 %** ✔, set off by the rollout | 0.9 s | `bad_image` 80 % ✔ (re-run after recovery) |
| `oom` (payments) | 3m57s | `chaos_experiment` 75 % ✘; `oom` only 55 % | 0.6 s | **`oom` 90 %** ✔, set off by the chaos switch |
| `db-connections` | 5m56s | **`db_connections_exhausted` 75 %** ✔; 5 causes ruled out | 0.7 s | same ✔ |

**What the OOM drill found:** the pod was OOMKilled at about 07:55, the `OOMKilled` alert fired
and opened the incident at 07:55:50, and the investigation compared metrics *before* and
*after* that moment. The memory climb to the limit was therefore counted as the "before"
baseline; after the restart memory was back at 59 %, so "memory normal" contradicted `oom`
(−0.25). **Fix:** the baseline ends 10 minutes before the incident start
(`DETECTION_LEAD_MINUTES`). Re-run on the same incident: `oom` 90 % with memory, restarts and
the OOM kill as evidence, the chaos switch as what set it off. A regression test reproduces it.

Score on drills the rules had never seen: **2 of 3 with the deployed rules, 3 of 3 after the
fix**. The first OOM report stays stored (reports are never edited); investigating again adds a
newer one, which `GET /rca` and the postmortem draft use.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `errors: kubernetes: HTTPStatusError ... 403 Forbidden` | The Role is missing or doesn't allow that resource | `kubectl --context kind-incidentlens -n incidentlens get role,rolebinding investigator`; check `rbac.rules` in the values file |
| `errors: kubernetes: ... 401 Unauthorized` | No token in the pod (`automountToken: false`) | `serviceAccount.automountToken: true` in `values/investigator.yaml` |
| `errors: prometheus/loki/tempo: ConnectError` | The monitoring stack is down or its address changed | `kubectl --context kind-incidentlens -n monitoring get pods,svc`; the `*_URL` settings |
| `errors: ... ReadTimeout` | A source took longer than `HTTP_TIMEOUT_SECONDS` (10 s) | Usually Loki on a long window; try again, or raise the timeout |
| 502 from the API | incident-manager is down | `kubectl --context kind-incidentlens -n incidentlens get pods -l app.kubernetes.io/name=incident-manager` |
| No `metric.*` evidence for a service | The recording rule `incidentlens:pod_service:info` is missing (monitoring chart not synced) | Check the rule in Prometheus (docs/alerts.md) |
| Locally: everything fails with `ConnectError` | A port-forward or `kubectl proxy` isn't running | Start the commands above, one window each |
| `stored: false`, `RCA_TOKEN is not set` | The investigator has no token | Create the Secret ([above](#create-the-rca-token-once-per-cluster)) and restart the investigator |
| `stored: false`, `... 401 Unauthorized` | The two sides have different tokens (e.g. only one was restarted after a rotation) | Restart both deployments |
| New incident-manager or investigator pod in `CreateContainerConfigError` | The Secret `investigator-rca-token` doesn't exist | `New-RcaToken`; the pods start by themselves within a minute |
| A report says `inconclusive` for an obvious incident | The evidence for it is gone (an old incident) or a source failed | Read `summary` and `missing_sources`; investigate while the incident is open |
