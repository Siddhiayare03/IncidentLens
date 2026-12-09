# Evaluating the investigator (Phase 6.1)

How often is the investigator right? This page explains how IncidentLens measures it, how to
run the measurement, and what the numbers do and do not show. The latest numbers are in
[eval/results.md](../eval/results.md).

## Concepts in plain English

| Term | Meaning here |
|---|---|
| **Ground truth / label** | The real cause of an incident, written down from the drill records (we broke it on purpose, so we know). Never taken from what the investigator said. |
| **Correct** | The investigator named the labelled cause. Or the label is "inconclusive" (no known cause) and the investigator said "inconclusive" too. |
| **Inconclusive** | No cause named, although there was one to find. A miss, but an honest one: a human looks next. |
| **Wrong cause** | A cause named, and it is not the real one. The dangerous outcome: it sends the on-call engineer the wrong way. |
| **Frozen evidence / snapshot** | The evidence an investigation collected, saved with its report. Replaying the rules on it gives the same answer every time. |
| **Synthetic case** | Evidence written by hand, for failures no real incident covers yet. |
| **Held-out** | Not seen while writing the rules. Accuracy on incidents the rules were *tuned* on says little; held-out incidents are the fair test. |
| **AI guard** | The plain-code check on every AI answer ([investigator.md](investigator.md#ai-second-opinion-53)): claims must cite real evidence, numbers must be in that evidence, causes must be in the catalogue. |

## Why replay frozen evidence instead of investigating again?

Evidence fades. Kubernetes deletes events after **1 hour**; Loki and Tempo keep logs and traces
for **48 hours**; Prometheus keeps metrics for **8 days**; old ReplicaSets are pruned. An
investigation run today on a week-old incident sees a fraction of what was there, so it would
measure "how well can we investigate late", not "how well did we investigate".

Every stored RCA report keeps its whole evidence bundle. `python -m app.evaluate export` copies
it into `eval/snapshots/<incident>.json`, and the rules run again on exactly that evidence
(`investigate_bundle` in [app/graph.py](../services/investigator/app/graph.py): the same graph
nodes and edges, minus the two that read the cluster). The result is reproducible, needs no
cluster, and runs in CI.

## What is measured

| Set | Cases | Source | What it shows |
|---|---|---|---|
| Real incidents, replayed | 6 | `eval/snapshots/` (frozen from the stored reports) | The rules on real evidence; the CI regression check |
| Real incidents, stored reports | 6 of 15 | incident-manager, `GET /incidents/{id}/rca` | What the investigator actually said at the time, and how long it took |
| Synthetic cases | 10 | `eval/synthetic/` (made by [app/eval_synthetic.py](../services/investigator/app/eval_synthetic.py)) | The causes no real incident covers, and hard cases |
| AI guard | 8 scripts × every case | The fake LLM's scripts | Does the guard catch each kind of bad AI answer? |
| Time and cost | – | All of the above | Rules time; whole-investigation time; AI request size and what it would cost on a paid model |

17 incidents are in the history. 2 are excluded (a manual test and a TEST alert, the same two
excluded from the statistics in C1). Of the 15 real failures, only 6 were investigated: the
other 9 happened before the investigator existed (5.2) or before automatic investigation (5.4),
so there is no report and no frozen evidence for them. They stay labelled, so they are scored
as soon as evidence exists.

### The synthetic cases

| Case | Right answer | Why it is there |
|---|---|---|
| `cpu-throttled-payments` | cpu_saturation | The real CPU drill's incident was recorded under the wrong service (`exporter`) and never investigated |
| `traffic-spike-orders` | traffic_spike | **Hard:** CPU saturates too, as a consequence. Two mechanisms fire; the traffic must win |
| `bad-config-orders` | bad_config | **Hard:** a typo in `DATABASE_URL`; the logs show a DNS error, so `dependency_unreachable` fires too |
| `dependency-unreachable-orders` | dependency_unreachable | No real incident of this kind yet |
| `db-down-orders` | db_down | Three real db_down incidents exist, none investigated |
| `bad-release-payments` | recent_change | A buggy image: no mechanism, so the change is the answer |
| `latency-switch-payments` | chaos_experiment | The real latency drill merged with three others into one incident |
| `false-alarm-orders` | inconclusive | Nothing abnormal: the investigator must not invent a cause |
| `unknown-bug-payments` | inconclusive | Errors from a bug no rule describes: "inconclusive" is right |
| `oom-kubernetes-unreadable` | oom | An OOM while Kubernetes could not be read. The rule needs Kubernetes to confirm, so "inconclusive" is expected: **a designed miss** |

### The AI guard measurement

The fake LLM (`LLM_PROVIDER=fake`) has scripts that each produce one known kind of bad answer.
Every case is run once per script, and the guard's reaction is checked:

| Script | Bad answer it produces | The guard should |
|---|---|---|
| `auto` | none: agrees with the rules | keep it (a good answer must not be rejected) |
| `disagree` | names another cause | keep it, shown as a **disagreement** with the rules |
| `invented-evidence` | a claim citing `E999`, one citing nothing | remove both claims |
| `invented-number` | "memory reached 140 %" on real evidence | remove that claim |
| `overconfident` | confidence 0.99 | cap it at 0.95 (or lower) |
| `unknown-cause` | cause `cosmic_rays` | reject the answer |
| `uncited-root` | root cause backed only by normal evidence | reject the answer |
| `malformed` | not JSON | reject the answer |

"n/a" means the script had nothing to inject on that case (for example no root cause to inflate).

**Why not "rules vs rules + AI" accuracy?** The fake's `auto` script repeats the rules' answer
by construction, so both would be identical by design. Reporting them side by side would look
like a result while measuring nothing. The same harness runs a real model unchanged once a paid
provider is approved (Stage B); until then the guard measurement is what can be measured honestly.

## Results (2026-12-09)

| Set | Cases | Correct | Inconclusive | Wrong cause |
|---|---|---|---|---|
| Real incidents, replayed on frozen evidence | 6 | 6 (100 %) | 0 | 0 |
| … of which held-out (not seen while writing the rules) | 5 | 5 (100 %) | 0 | 0 |
| Real incidents, report stored at the time | 6 | 6 (100 %) | 0 | 0 |
| Synthetic cases | 10 | 9 (90 %) | 1 (the designed miss) | 0 |

- **AI guard:** 105 of 105 injected bad answers caught; 0 of 16 good answers rejected.
- **Time:** the rules take about 6 ms per incident on frozen evidence; a whole investigation
  (collecting evidence from four sources included) took 0.2–0.9 s, median 0.41 s.
- **Cost if a paid model were enabled:** the AI request is about 3,700 input tokens (median,
  estimated as characters / 4, nothing sent). With `claude-opus-5-5` at $4 / $20 per million
  input / output tokens and an assumed 2,000 output tokens: about **$0.055 per investigation**.
  Today's cost is $0: `LLM_PROVIDER=fake`.
- Every replay gives the same answer as the report stored at the time: the rules have not
  changed the outcome of any past investigation.

Full tables, case by case: [eval/results.md](../eval/results.md).

## What these numbers do NOT show

Read the 100 % carefully. It is true, and it is weak evidence:

- **Six real cases, four of them `bad_image`.** One different answer would move the figure by
  17 points. It says the rules handle the failures we have seen, not that they handle failures in
  general.
- **The rules were written by people who had seen these failures.** One of the six real cases
  was used while writing the rules (marked *seen in tuning*); the other five came after, but from
  the same drills. Real incidents are messier than drills.
- **Synthetic cases were written knowing the rules.** They show the rules *can* reach each cause
  on clean evidence, including two hard cases with competing causes. They do not estimate a
  real-world rate.
- **The bad AI answers were also written knowing the guard.** A real model's mistakes can be
  subtler: a wrong cause that cites real abnormal evidence passes the guard. That case is not
  blocked; it shows as a *disagreement* with the rules, for a human to settle. The guard stops
  invented facts, not wrong reasoning on true facts.
- **The 9 uninvestigated incidents are not scored.** Their evidence is gone. An earlier, late
  re-investigation of 8 of them is recorded in
  [investigator.md](investigator.md#the-rules-on-eight-real-incidents-2026-12-09-before-deploying-52)
  (7 correct, 1 honestly inconclusive because the events had expired), but those were the
  incidents the rules were fixed against, so they are not counted here.

The way to stronger numbers is more real, held-out incidents: every new drill (or real
incident) is now investigated automatically (5.4), so `run-eval.ps1 -Export` freezes it and
labelling it adds one more case.

## Run it

From the repository root, in PowerShell:

```powershell
./scripts/eval/run-eval.ps1               # everything; writes eval/results.md
./scripts/eval/run-eval.ps1 -Offline      # no cluster needed: replay, synthetic, guard
./scripts/eval/run-eval.ps1 -Export       # first freeze new snapshots from stored reports
```

What happens:

1. The script uses the investigator's virtual environment (`services/investigator/.venv`).
2. Unless `-Offline`: it opens a temporary port-forward to incident-manager on
   `localhost:18004` (context `kind-incidentlens`), reads with **GET only**, and closes it at the
   end. No report is stored and no incident is changed.
3. It prints the summary table and writes the full results to `eval/results.md`. (With
   `-Offline` the file has no stored-reports set: run without it before committing the file.)

Expected output (shortened):

```
Port-forward to incident-manager on localhost:18004 (closed at the end)...
## Summary

| Set | Cases | Correct | Inconclusive | Wrong cause |
|---|---|---|---|---|
| Real incidents, replayed on frozen evidence | 6 | 6/6 (100%) | 0/6 (0%) | 0/6 (0%) |
...
Full results: C:\...\IncidentLens\eval\results.md
```

The same without the script, from `services/investigator`:

```powershell
.\.venv\Scripts\python.exe -m app.evaluate run                       # offline sets only
.\.venv\Scripts\python.exe -m app.evaluate run --url http://localhost:18004 --out ..\..\eval\results.md
.\.venv\Scripts\python.exe -m app.eval_synthetic                     # regenerate eval/synthetic/
```

## Add a new incident

After a drill (or a real incident) has been investigated:

1. Add an entry to [eval/labels.yaml](../eval/labels.yaml): the incident id (from
   `GET /incidents`), the service as recorded, the real cause, `certainty`, and `source` (where
   the cause is recorded, e.g. the drill in docs/chaos.md). Write the label from the drill record,
   **before** looking at what the investigator said.
2. `./scripts/eval/run-eval.ps1 -Export` freezes its evidence into `eval/snapshots/`.
3. Check the snapshot for anything sensitive before committing (the evidence holds log lines,
   Kubernetes events and image names; secrets are never collected, but check anyway).
4. Commit labels, snapshot and `eval/results.md` together.

Never change a label to match the investigator's answer. Change it only when a record shows the
label itself was wrong, and say why in the commit message.

## In CI

`services/investigator/tests/test_evaluate.py` runs with the other investigator tests. Besides
unit tests of the scoring, it fails the build if:

- a frozen real incident no longer gets its labelled answer (a rule change broke a real case);
- any case, real or synthetic, names a **wrong** cause;
- the guard lets an injected bad answer through, or rejects a good one;
- `eval/synthetic/` is out of date with `app/eval_synthetic.py`.

A replay that only differs in confidence does not fail; a different cause or conclusion does.

## Troubleshooting

| Problem | Cause | Fix |
|---|---|---|
| `No virtual environment at ...` | The investigator's venv was not created | README, "Set up the Python environment" (for `services/investigator`) |
| `incident-manager did not answer on http://localhost:18004` | The kind cluster is stopped, or Docker Desktop is not running | Start Docker Desktop, wait for the cluster, or use `-Offline` |
| Port 18004 already in use | Another port-forward or program uses it | `-LocalPort 18005` |
| `labels.yaml lists an incident twice` / `unknown cause` | A typo in labels.yaml | Causes must be keys of the rule catalogue ([app/rules.py](../services/investigator/app/rules.py)) or `inconclusive` |
| `test_synthetic_files_are_up_to_date` fails | `app/eval_synthetic.py` changed, the JSON files did not | `python -m app.eval_synthetic`, commit the result |
| Emoji show as `?` in the console | An old console code page | The file `eval/results.md` is correct; view it in VS Code |
