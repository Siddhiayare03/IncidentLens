# Postmortem: <short title>

<!--
Copy this file to docs/postmortems/YYYY-MM-DD-short-name.md, or start from the draft that
incident-manager generates (it fills in everything marked "auto" below):

  Invoke-WebRequest http://localhost:8004/incidents/<id>/postmortem -OutFile docs\postmortems\YYYY-MM-DD-short-name.md

Blameless: describe what happened and why the system allowed it, never who is to blame.
The headings must stay the same as in services/incident-manager/app/postmortem.py
(a test checks this).
-->

| | |
|---|---|
| Service | <service> (auto) |
| Severity | sev1–sev4 (auto) |
| Status | resolved / closed (auto) |
| Opened by | alertmanager / manual (auto) |
| Authors | <who wrote this> |

## Summary

Two or three sentences: what broke, who was affected, how it was fixed.

## Impact

- **Service:** (auto)
- **Duration (problem began → recovered):** (auto)
- **User impact:** what users noticed (errors, slowness, nothing?). How many requests failed? Use the SLO dashboard.
- **Error budget used:** from the SLO dashboard, if the service has SLOs.

## Timeline

All times UTC. The draft lists every event incident-manager recorded (alerts, status and severity changes, notes). Add what happened outside it: deploys, commands you ran, messages.

| Time | Event | By |
|---|---|---|
| | | |

## Detection and response

| Measure | From → to | Time |
|---|---|---|
| Time to detect | problem began → monitoring noticed | (auto) |
| Time to acknowledge | noticed → a human acknowledged | (auto) |
| Time to recover | problem began → users no longer affected | (auto) |

- **How was it detected?** Which alert or person noticed first? Could it have been sooner?

## Alerts

The alerts attached to the incident, with links to their runbooks (auto).

| Alert | Category | Severity | Fired | Ended | Runbook |
|---|---|---|---|---|---|
| | | | | | |

## Root cause

The underlying cause, with the evidence: log lines, metric graphs, Kubernetes events, traces. Ask "why?" until you reach something you can change (the "5 whys"). "Human error" is never a root cause: ask why the system made the mistake easy.

## Contributing factors

What made it more likely, bigger, or slower to fix: a missing alert, an unclear runbook, no test for this case...

## What went well

-

## What went poorly

-

## Action items

Each one specific, with an owner and a due date. Type: **prevent** (it can't happen again), **detect** (we'd notice sooner), **mitigate** (it would hurt less or be fixed faster).

| Action | Type | Owner | Due | Status |
|---|---|---|---|---|
| | | | | |

## Lessons learned

What the team learned that applies beyond this incident.
