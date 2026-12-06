# Runbook: IncidentLensCPUThrottling

**Severity:** warning · **Fires when:** a container was throttled in more than 50% of CPU periods for 10 minutes · Rule: `incidentlens.kubernetes` in `deploy/helm/incidentlens-monitoring/rules/incidentlens-alerts.yaml`

First: acknowledge the incident ([README, step 2](README.md#how-to-respond-to-any-incident)).

## Meaning

The container wanted more CPU than its limit (250m = a quarter of one core). Linux makes it wait (*throttles* it) for the rest of each 100 ms period, so every request takes longer.

## Impact

Slower responses. If bad enough, `HighLatency` and the latency budget alerts fire too.

## Triage

1. **Is it hurting users?** Grafana → **Service Overview** → **CPU throttling** next to **P95 latency**. Throttling with normal latency is a warning; with high latency it's a real problem ([incidentlens-high-latency.md](incidentlens-high-latency.md)).
2. **Why does it need more CPU?** **Request rate**: more traffic? Or the same traffic but more work per request (a new version)?
3. **Just after a restart?** A starting Python service briefly needs more CPU than its limit (loading FastAPI and OpenTelemetry). That shows as *Pending* for a minute or two and doesn't fire (the `for:` is 10 minutes). Firing means it lasted.

```powershell
$svc = "payments"     # from the alert
kubectl --context kind-incidentlens -n incidentlens get deploy $svc -o jsonpath='{.spec.template.spec.containers[0].resources}'
```

Expected: `"limits":{"cpu":"250m",...}`. A much lower value (e.g. `5m`) means someone changed it: the CPU-starvation test in [slo.md](../slo.md#try-it-starve-a-service-of-cpu) or Milestone 4.6's chaos test.

## Likely causes

| Cause | How to confirm |
|---|---|
| More traffic | **Request rate** went up at the same time |
| A slower code path in a new version | Started after a deploy; same traffic |
| CPU limit lowered (drill or mistake) | The command above shows a lower limit than in Git |

## Mitigate

1. **Limit lowered by hand:** resume Argo CD, which restores the limit from Git ([gitops.md, Pause an app](../gitops.md#pause-an-app-drills-incidents)).
2. **More traffic, normal behaviour:** add a replica or raise `resources.limits.cpu` in `deploy/helm/values/<service>.yaml` through a pull request.
3. **New version is heavier:** roll back ([gitops.md, Roll back](../gitops.md#roll-back)), then profile the code.

## Verify

**CPU throttling** under 50% for 10 minutes → the alert clears; P95 latency back to normal.

## Escalate

If the node itself is out of CPU, giving one service more won't help: reduce load or give Docker Desktop more CPUs. Check with `kubectl --context kind-incidentlens describe node` → **Allocated resources** (the requests and limits already promised), or Prometheus: `sum(rate(container_cpu_usage_seconds_total{container!=""}[5m]))` vs. the node's CPU count.
