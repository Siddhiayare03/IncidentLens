# Postmortems

A **postmortem** is a written review of an incident, done after it is over: what happened, how it was detected and fixed, why it happened, and what we will change so it doesn't happen again (or hurts less).

It is the last step of the incident lifecycle (13. *Postmortem documentation*), and the reason incidents are worth recording at all: the same failure shouldn't surprise us twice.

## Blameless

Postmortems describe **what the system allowed**, never **who** made a mistake. "Siddhi pushed a bad tag" teaches nothing; "a wrong image tag could reach the cluster because nothing checks that the tag exists before deploying" leads to a fix. People share what really happened only if they won't be blamed for it, and without that the postmortem is fiction.

## When to write one

- Every **sev1** and **sev2** incident.
- Any **fast burn** of an error budget, or an SLO missed ([slo.md, Error budget policy](../slo.md#error-budget-policy)).
- Any incident where something surprising happened (an alert didn't fire, a runbook was wrong), whatever its severity.
- Chaos drills (Milestone 4.6): short ones, to record what the drill proved.

Write it within a few days, while people still remember.

## How

**1. Generate the draft.** incident-manager fills in everything it knows: times, durations (time to detect, acknowledge, recover), the full timeline, the alerts with runbook links. Sections that need judgement are marked `_TODO_`.

```powershell
kubectl --context kind-incidentlens -n incidentlens port-forward svc/incident-manager 8004:8004   # in a second terminal
$id = "<incident id>"     # e.g. from: (Invoke-RestMethod "http://localhost:8004/incidents?status=resolved").items | Select-Object id, title
Invoke-WebRequest "http://localhost:8004/incidents/$id/postmortem" -OutFile docs\postmortems\2026-12-06-short-name.md
```

Expected: a Markdown file starting with `# Postmortem: <incident title>`. If the incident is still open, the draft begins with a warning: resolve it first, then generate again.

**Before generating**, correct the start time if you know when the problem really began (a deploy, the moment a drill started). Otherwise time to detect shows 0:

```powershell
Invoke-RestMethod -Method Patch "http://localhost:8004/incidents/$id" -ContentType "application/json" -Body '{"started_at": "2026-12-06T10:15:00Z", "actor": "<your name>"}'
```

**2. Complete the TODO sections** ([TEMPLATE.md](TEMPLATE.md) explains each one). The most important:

- **Root cause:** ask "why?" until you reach something you can change. Back every claim with evidence: a log line, a graph, a Kubernetes event.
- **Action items:** specific, each with an owner and a due date. Classify them: *prevent* (can't happen again), *detect* (we'd notice sooner), *mitigate* (would hurt less or be fixed faster). "Be more careful" is not an action item.

**3. Review it through a pull request** like code, so others can question it. Then close the incident:

```powershell
Invoke-RestMethod -Method Patch "http://localhost:8004/incidents/$id" -ContentType "application/json" -Body '{"status": "closed", "actor": "<your name>"}'
```

## Files

| File | Purpose |
|---|---|
| [TEMPLATE.md](TEMPLATE.md) | The sections, with guidance. Its headings must match the generated draft (a test in `services/incident-manager/tests/test_postmortem.py` checks this) |
| `YYYY-MM-DD-short-name.md` | One completed postmortem per incident |

## Postmortems

| Date | Incident | Severity |
|---|---|---|
| 2026-12-06 | [orders: container image cannot be pulled (drill)](2026-12-06-orders-bad-image.md) | sev4 |
