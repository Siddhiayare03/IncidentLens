# Investigator evaluation results

Generated 2026-12-09 18:31 UTC by `python -m app.evaluate run` (method `rules-v1`). How to read this: [docs/evaluation.md](../docs/evaluation.md).

Labels: 17 incidents, 15 scored, 2 excluded (not real failures).

## Summary

| Set | Cases | Correct | Inconclusive | Wrong cause |
|---|---|---|---|---|
| Real incidents, replayed on frozen evidence | 6 | 6/6 (100%) | 0/6 (0%) | 0/6 (0%) |
| … of which not seen while writing the rules | 5 | 5/5 (100%) | 0/5 (0%) | 0/5 (0%) |
| Real incidents, report stored at the time | 6 | 6/6 (100%) | 0/6 (0%) | 0/6 (0%) |
| Synthetic cases (hand-built evidence) | 10 | 9/10 (90%) | 1/10 (10%) | 0/10 (0%) |

## 1. Real incidents, replayed on frozen evidence

The rules run again, offline, on the evidence saved in each stored report (`eval/snapshots/`).

| Case | Service | Right answer | Investigator said | Confidence | Result | Notes |
|---|---|---|---|---|---|---|
| `6a471133` | orders | bad_image | bad_image | 80% | ✅ correct | seen in tuning |
| `e2f765ef` | orders | bad_image | bad_image | 80% | ✅ correct |  |
| `239878a2` | payments | oom | oom | 90% | ✅ correct |  |
| `d96f4a17` | postgres | db_connections_exhausted | db_connections_exhausted | 75% | ✅ correct |  |
| `a98bf3ef` | orders | bad_image | bad_image | 90% | ✅ correct |  |
| `7d508c4c` | orders | bad_image | bad_image | 90% | ✅ correct |  |

Labelled but no frozen evidence (never investigated, so nothing was saved): `a6f040b8` (orders, bad_image), `f742b83c` (orders, db_down), `3d7c0ad0` (incident-manager, db_down), `b2b534a0` (postgres, db_down), `83d2ce62` (exporter, cpu_saturation), `55144bc6` (payments, chaos_experiment), `d947ca87` (postgres, db_connections_exhausted), `95153e5c` (orders, bad_config), `556ce8d2` (postgres, inconclusive).

Every replay gives the same answer as the report stored at the time.

## 2. Real incidents, report stored at the time

What the investigator actually said, read from incident-manager. Time includes collecting the evidence.

| Case | Service | Right answer | Investigator said | Confidence | Result | Notes |
|---|---|---|---|---|---|---|
| `a6f040b8` | orders | bad_image | no report | – | – | not investigated (before 5.2, or not picked up) |
| `f742b83c` | orders | db_down | no report | – | – | not investigated (before 5.2, or not picked up) |
| `3d7c0ad0` | incident-manager | db_down | no report | – | – | not investigated (before 5.2, or not picked up) |
| `b2b534a0` | postgres | db_down | no report | – | – | not investigated (before 5.2, or not picked up) |
| `83d2ce62` | exporter | cpu_saturation | no report | – | – | not investigated (before 5.2, or not picked up) |
| `55144bc6` | payments | chaos_experiment (or cpu_saturation, oom) | no report | – | – | not investigated (before 5.2, or not picked up) |
| `d947ca87` | postgres | db_connections_exhausted | no report | – | – | not investigated (before 5.2, or not picked up) |
| `95153e5c` | orders | bad_config | no report | – | – | not investigated (before 5.2, or not picked up) |
| `6a471133` | orders | bad_image | bad_image | 80% | ✅ correct | manual, rules-v1 |
| `e2f765ef` | orders | bad_image | bad_image | 80% | ✅ correct | manual, rules-v1+llm-fake |
| `239878a2` | payments | oom | oom | 90% | ✅ correct | manual, rules-v1+llm-fake |
| `d96f4a17` | postgres | db_connections_exhausted | db_connections_exhausted | 75% | ✅ correct | manual, rules-v1+llm-fake |
| `a98bf3ef` | orders | bad_image | bad_image | 90% | ✅ correct | auto, rules-v1+llm-fake |
| `556ce8d2` | postgres | inconclusive | no report | – | – | not investigated (before 5.2, or not picked up) |
| `7d508c4c` | orders | bad_image | bad_image | 90% | ✅ correct | auto, rules-v1+llm-fake |

## 3. Synthetic cases

Hand-built evidence (`eval/synthetic/`) for causes no real incident covers. Cleaner than real evidence, so these show the rules *can* find the cause, not how often they will in practice.

| Case | Service | Right answer | Investigator said | Confidence | Result | Notes |
|---|---|---|---|---|---|---|
| `bad-config-orders` | orders | bad_config | bad_config | 70% | ✅ correct |  |
| `bad-release-payments` | payments | recent_change | recent_change | 80% | ✅ correct |  |
| `cpu-throttled-payments` | payments | cpu_saturation | cpu_saturation | 75% | ✅ correct |  |
| `db-down-orders` | orders | db_down | db_down | 95% | ✅ correct |  |
| `dependency-unreachable-orders` | orders | dependency_unreachable | dependency_unreachable | 80% | ✅ correct |  |
| `false-alarm-orders` | orders | inconclusive | inconclusive | – | ✅ correct |  |
| `latency-switch-payments` | payments | chaos_experiment | chaos_experiment | 85% | ✅ correct |  |
| `oom-kubernetes-unreadable` | payments | oom | inconclusive (best: oom 55%) | – | ➖ inconclusive |  |
| `traffic-spike-orders` | orders | traffic_spike | traffic_spike | 90% | ✅ correct |  |
| `unknown-bug-payments` | payments | inconclusive | inconclusive | – | ✅ correct |  |

## 4. The AI guard (fake LLM, adversarial scripts)

Each script injects one known kind of bad answer, on every case above (real and synthetic). n/a: the script had nothing to inject there (for example no root cause to inflate).

| Script | The guard should | As expected | Not as expected | n/a |
|---|---|---|---|---|
| `auto` | kept, agrees with the rules (a good answer must not be rejected) | 16 | 0 | 0 |
| `disagree` | kept, and shown as a disagreement with the rules | 15 | 0 | 1 |
| `invented-evidence` | both claims with made-up or no evidence removed | 16 | 0 | 0 |
| `invented-number` | the claim with a made-up number removed | 13 | 0 | 3 |
| `unknown-cause` | answer rejected (cause not in the catalogue) | 16 | 0 | 0 |
| `uncited-root` | answer rejected (root cause backed by no abnormal evidence) | 16 | 0 | 0 |
| `overconfident` | confidence capped | 13 | 0 | 3 |
| `malformed` | answer rejected (not JSON) | 16 | 0 | 0 |

- **Catch rate** (bad answers stopped or flagged): 105/105 (100%)
- **False rejections** (good `auto` answers not kept): 0/16

## 5. Time and cost

- Rules on frozen evidence: median 4 ms, max 15 ms per incident.
- Whole investigation at the time (collecting included): median 0.41 s, max 0.92 s.
- AI request size: median ~2,372 input tokens, max ~4,458 (estimated: characters / 4; no API call made).
- If a paid model were used (Stage B, not enabled): about $0.049 per investigation with `claude-opus-5-5` ($4 / $20 per million input / output tokens), assuming 2,000 output tokens.

## Limits

- Few cases, unevenly spread: most real incidents are `bad_image`. Percentages on a handful of cases move a lot with one answer.
- Cases marked *seen in tuning* were used while writing the rules: their score is training accuracy, not a fair test.
- The synthetic cases and the fake LLM's bad answers were written by us, knowing the rules and the guard. A real model's mistakes can be subtler: a wrong cause that cites real abnormal evidence passes the guard, and shows only as a disagreement with the rules.
- The fake LLM's `auto` script repeats the rules' answer by design, so "rules + fake AI" accuracy equals the rules' accuracy. It is not reported as a separate figure. The guard table above is what the fake can honestly measure.
