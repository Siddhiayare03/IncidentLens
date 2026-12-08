# Load testing (Locust)

Milestone 4.7. How much traffic can each service take before it breaks its SLO, and what runs
out first? A load test answers that with numbers instead of guesses.

- Test: [`loadtest/locustfile.py`](../loadtest/locustfile.py)
- Runs as: the Job [`deploy/loadtest/locust-job.yaml`](../deploy/loadtest/locust-job.yaml), inside the cluster
- Started by: [`scripts/loadtest/loadtest.ps1`](../scripts/loadtest/loadtest.ps1)

## Concepts in plain English

| Term | Meaning |
|---|---|
| **Load test** | Send many requests on purpose and watch how the system behaves. Different from the [traffic generator](slo.md) (~1 request/s, always on), which only keeps the SLO numbers alive. |
| **Locust** | A Python load-testing tool. You describe what one *user* does in Python; Locust runs many of them at once. |
| **User** | One simulated client. Here each user sends a request, waits 0.2–1.0 s, sends the next one: about **1.7 requests/s per user**. |
| **RPS** | Requests per second, the load the service actually receives. |
| **p95 / p99** | The 95th / 99th percentile response time: 95 % / 99 % of requests were faster. Averages hide the slow requests that users notice; percentiles don't. Our latency SLO uses 0.5 s. |
| **Saturation** | A resource is used up (here: CPU). Past that point, more load doesn't mean more work done, only longer queues. |
| **Capacity** | The highest load a service handles while still meeting its SLO. |
| **Step test** | Raise the load in stages (10 → 25 → 50 → 100 users) and measure each stage: the stage where the SLO breaks shows the capacity. |
| **CPU throttling** | The pod used its whole CPU limit (`250m` = a quarter of one core) in a 100 ms period and has to wait for the next one. See [chaos.md](chaos.md) (the `cpu` drill). |

## What the test does

Three user types, one per service, so the load is split evenly (30 users = 10 per service):

| User | Requests (weight) | Counted as success |
|---|---|---|
| Orders | `GET /orders` (10), `GET /orders/<missing id>` (2), `POST /orders` (1) | 200, 404, 201 |
| Payments | `GET /payments` (10), `POST /payments` with an empty body (2) | 200, 422 |
| Inventory | `GET /inventory` (10), `GET /inventory/item-001` (2) | 200 |

- **Expected 4xx count as success**, the same way the [availability SLO](slo.md) counts them: only 5xx,
  timeouts and refused connections are failures.
- **Writes are rare on purpose.** About 5 % of orders requests create an order (a real PostgreSQL
  row, `customer_id = "loadtest"`). No valid payment is created: payments keeps them in memory
  and `GET /payments` returns all of them, so thousands of test payments would make the service
  slower and use up its 128 MiB, and we would measure our own test data.

### Why inside the cluster, not from Windows

From Windows the requests would have to go through `kubectl port-forward`: one slow tunnel. We
would measure the tunnel, not the services. In the cluster, Locust talks to the services
directly, like another service would. Locust gets up to 1 CPU, so it is never the bottleneck.

## Run it

Prerequisites: the kind cluster is running, and the services, Prometheus and incident-manager are
healthy (`kubectl --context kind-incidentlens -n incidentlens get pods`).

```powershell
# Step test (default): 10 -> 25 -> 50 -> 100 users, 3 minutes each, ~14 minutes in total
./scripts/loadtest/loadtest.ps1

# Constant load: 30 users for 5 minutes
./scripts/loadtest/loadtest.ps1 -Mode constant -Users 30 -Duration 5m

# Your own stages
./scripts/loadtest/loadtest.ps1 -StepUsers 10,20,40 -StepSeconds 120
```

What the script does:

1. Puts `loadtest/locustfile.py` into the ConfigMap `locustfile` (a small Kubernetes object
   holding a file).
2. Starts the Job `loadtest-locust` with your settings and prints the progress every minute.
3. Prints **Locust's results**: what the *users* saw (requests, failures, percentiles per request).
4. Asks Prometheus what the *services* saw. For the step test there is one row per stage,
   measured over the last 2 minutes of the stage (the ramp-up is left out).
5. Lists the IncidentLens alerts that started during the test, then deletes the Job and ConfigMap.

Watch it live in Grafana (`IncidentLens service overview`: requests, latency, CPU).

Expected output (shortened):

```text
Load test started at 18:28:26 UTC: step: 10 -> 25 -> 50 -> 100 users, 180 s each (12 min)
  1 min 02 s of ~12 min
...
===== Locust (what the users saw) =====
Type     Name               # reqs      # fails |    Avg     Min     Max    Med |   req/s
GET      /orders              6807     0(0.00%) |    617       8    5059    400 |    9.44
...
===== Prometheus (what the services saw) =====
Stage     Service   Req/s p95 ms  p99 ms  5xx % CPU m Throttled % DB conns
50 users  orders    16.3  892 !   1,205 ! 0.00  247   98             12.00
...
IncidentLens alerts that started during the test:
IncidentLensHighLatency  orders  firing  18:35:29 UTC
```

`!` marks a percentile above 0.5 s, the latency SLO threshold. The warning
`The following option(s) will be ignored: --users, --spawn-rate, --run-time` in a step test is
normal: the step shape sets the users and the end itself.

To run Locust **on Windows with its web UI** (to learn the tool, not to measure):

```powershell
cd loadtest
python -m venv .venv; .\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
kubectl --context kind-incidentlens -n incidentlens port-forward svc/inventory 8003:8003   # in a second window
$env:INVENTORY_URL = 'http://localhost:8003'
locust -f locustfile.py InventoryUser     # open http://localhost:8089
```

## Safety

- **Local cluster only:** every `kubectl` call passes `--context kind-incidentlens`.
- **Capped:** at most 100 users (in the locustfile *and* the script). The Job is killed after
  30 minutes whatever happens (`activeDeadlineSeconds`) and is never retried (`backoffLimit: 0`).
- **Nothing is changed:** no service setting, limit or alert is touched; only load is added.
- **It spends real error budget and opens incidents.** See the results below: one step test used
  up orders' whole latency budget for the week. That's expected in this lab. In a real company you
  would load-test a staging copy, or mark test traffic so the SLO can leave it out.
- Orders created by the test stay in the database (`customer_id = 'loadtest'`, ~700 rows per
  step test). `GET /orders` returns only the newest 50, so they don't slow it down.

## Measured (2026-12-08, kind cluster, 1 pod per service, CPU limit 250m)

Step test, 3 minutes per stage. Locust: **43,295 requests, 0 failures**.

| Stage | Service | Req/s | p95 | p99 | 5xx | CPU used | Throttled | DB connections |
|---|---|---|---|---|---|---|---|---|
| 10 users | orders | 5.4 | 22 ms | 47 ms | 0 % | 62m | 2 % | 6 |
| | payments | 5.4 | 5 ms | 8 ms | 0 % | 25m | 0 % | |
| | inventory | 6.9 | 5 ms | 5 ms | 0 % | 31m | 0 % | |
| 25 users | orders | 13.0 | 121 ms | 241 ms | 0 % | 151m | 24 % | 8 |
| | payments | 13.6 | 5 ms | 111 ms | 0 % | 67m | 2 % | |
| | inventory | 15.0 | 5 ms | 9 ms | 0 % | 68m | 0 % | |
| 50 users | orders | 16.3 | **892 ms** | **1.2 s** | 0 % | **247m** | **98 %** | 12 |
| | payments | 25.2 | 8 ms | 167 ms | 0 % | 126m | 9 % | |
| | inventory | 28.0 | 9 ms | 78 ms | 0 % | 118m | 9 % | |
| 100 users | orders | 16.7 | **2.4 s** | **3.3 s** | 0 % | **250m** | **100 %** | 14 |
| | payments | 50.4 | 212 ms | 415 ms | 0 % | 235m | 69 % | |
| | inventory | 50.8 | 234 ms | 458 ms | 0 % | 236m | 75 % | |

Alerts: `IncidentLensHighLatency` (orders) fired at 18:40:29, 6 minutes after the 50-user stage
started; `IncidentLensLatencyBudgetFastBurn` (orders, "burning 32x too fast") at 18:40:22.
`CPUThrottling` went pending for all three. Both orders alerts were recorded within 20 seconds.

### Capacity (what this means)

| Service | Capacity within the SLO | What runs out first |
|---|---|---|
| **orders** | **~13 requests/s** (25 users: p95 121 ms). It can't go past ~16.5 requests/s | CPU: its 250m limit, 100 % throttled. Each request costs ~15 ms of CPU (a database read of 50 rows + JSON), 4–5× more than the others |
| **payments** | **~50 requests/s**, with p95 at 212 ms (still under 0.5 s) but close to the edge | CPU: 235m of 250m, 69 % throttled |
| **inventory** | **~50 requests/s**, p95 234 ms, same as payments | CPU: 236m of 250m, 75 % throttled |

For comparison, normal traffic is ~0.3 requests/s per service: plenty of headroom for this lab.

### What the test found

1. **Overload shows up as slowness, not as errors.** Not one 5xx in 43,295 requests: orders just
   queued requests (p95 from 121 ms to 2.4 s). The **availability SLO saw nothing**; only the
   **latency SLO** and its alerts caught the overload. That's why both SLIs are needed.
2. **orders' limit is its CPU, not the database.** At 100 % throttling the database had only 14
   of its 100 connections open, all services together (orders' pool allows 10). More CPU (or a second pod) would help; a bigger
   connection pool would not.
3. **Past saturation, more users bring no more work done.** orders did 16.3 requests/s at 50
   users and 16.7 at 100: the extra users only waited longer.
4. **A load test spends real error budget.** orders' 7-day latency budget went from about full
   to **−1,470 %** (thousands of slow requests against a week of ~1 request/s). The SLO shows
   "broken" until those requests leave the 7-day window (2026-12-15). Under the
   [error budget policy](slo.md#error-budget-policy) a planned test is written
   down but doesn't trigger the feature freeze.
5. **Alerts joined the earlier incident.** The orders alerts reopened the `bad-config` drill's
   incident (resolved 28 minutes before): incident-manager reopens an incident when the same
   service fires again within 30 minutes ([incident-manager.md](incident-manager.md)).
6. **The first requests were slower** (one `GET /orders` took 2 s at 5 users): new database
   connections and cold code paths. Percentiles over a whole run hide this; the per-stage table
   doesn't.

Not done here, for later phases: scaling orders (more CPU or 2 replicas, then re-measure), and
autoscaling (HPA) based on these numbers.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `A load test is already running` | The previous Job is still active | Wait, or `kubectl --context kind-incidentlens -n incidentlens delete job loadtest-locust` |
| Job pod `ContainerCreating` for a minute | First run: the Locust image (~150 MB) is being pulled | Wait; later runs start in seconds |
| Job pod `CreateContainerConfigError` | ConfigMap `locustfile` is missing (e.g. deleted while running) | Run the script again: it recreates it |
| All Prometheus columns `-` | Prometheus had no data for that moment (it was restarting, or the PC slept) | Check `kubectl --context kind-incidentlens -n monitoring get pods`; keep the PC awake during long tests |
| Locust shows failures with status `0` | Connection refused or timeout: the service pod restarted or isn't ready | `kubectl --context kind-incidentlens -n incidentlens get pods`; look for OOMKilled / restarts |
| Locust's p95 differs from Prometheus' | Locust measures the whole trip (including the network and waiting to connect) over the whole run; Prometheus measures inside the service per stage, from histogram buckets (approximate) | Expected; compare stages, not exact numbers |
| `CPU usage > 90%` warning from Locust | Locust itself is the bottleneck | Raise its CPU limit in the Job, or lower `-StepUsers` |
