# Network policies: which pod may talk to which (C5-3)

By default, every pod in a Kubernetes cluster can connect to every other pod. That is
convenient, but it means one compromised pod (say, payments) could call incident-manager or
the remediator directly. IncidentLens now works the other way round in the `incidentlens`
namespace: **no pod accepts an incoming connection unless a rule says it may**.

## Concepts in plain English

| Term | Meaning |
|---|---|
| **NetworkPolicy** | A firewall rule for pods, written as a Kubernetes object. It selects pods by their labels and lists who may connect to them, and on which ports |
| **Ingress / egress** | Incoming / outgoing connections. These policies only restrict **ingress** |
| **Default deny** | A policy that selects every pod and allows nothing. From then on, only what another policy allows gets through |
| **kindnet** | The network plugin of our kind cluster. It is the part that actually enforces the policies (without an enforcing plugin, NetworkPolicies are silently ignored) |

Policies add up: a connection is allowed if **any** policy that selects the target pod allows
it. So `default-deny-ingress` plus the allow rules give exactly the list below.

## The rules

Files in `deploy/network/`, deployed by the Argo CD app `network-policies`
(`deploy/argocd/apps/network-policies.yaml`). The database rule is older and lives with the
database (`deploy/postgres/networkpolicy.yaml`, [database.md](database.md)).

| Target (port) | May connect | Why | File |
|---|---|---|---|
| orders 8001, payments 8002, inventory 8003 | traffic-generator, loadtest-locust, Prometheus | Synthetic traffic, load tests, `/metrics` | `business-services.yaml` |
| incident-manager 8004 | investigator, remediator, Alertmanager, Prometheus | RCA reports and incident reads, remediation, the alert webhook, `/metrics` | `incident-manager.yaml` |
| investigator 8005, remediator 8006 | Prometheus | `/metrics` only: nobody calls them, they poll incident-manager | `investigator-remediator.yaml` |
| postgres 5432 / 9187 | incident-manager, orders, provisioning Job, chaos connection hog / Prometheus | SQL / exporter metrics | `deploy/postgres/networkpolicy.yaml` |
| every other pod (traffic-generator, Jobs) | nobody | They receive no connections | `default-deny-ingress.yaml` |

Pods are identified by their `app.kubernetes.io/name` label; Prometheus and Alertmanager
additionally by their namespace (`monitoring`). Both conditions in one `from` entry mean AND.

**Order of application:** the allow rules have the Argo CD sync wave `0`, the default deny
wave `1`. Argo CD applies wave 0 first, so there is never a moment with the deny and without
the allows.

## What is not affected

Tested on this cluster before the rules were written (a throwaway namespace with a deny-all
policy, C5-3):

| Traffic | Why it still works |
|---|---|
| Health probes (`/ready`, `/health`) | The kubelet connects from the **node**, and kindnet lets node traffic through. The test pod stayed Ready with 0 restarts |
| The preflight's `kubectl get --raw .../proxy/...` | The API server runs on the node too: same reason |
| `kubectl port-forward` (remediate.ps1, chaos.ps1, run-eval.ps1, generate-traffic.ps1) | The connection is made inside the pod by the container runtime, not over the pod network |
| Logs (Alloy) | Alloy reads logs through the Kubernetes API, not from the pods |
| Outgoing traffic (Discord, OpenTelemetry to Alloy, queries to Prometheus, Loki, Tempo, the Kubernetes and Argo CD APIs) | Only ingress is restricted |

Node traffic being allowed is a kindnet behaviour. Another network plugin (for example on a
cloud cluster) may block it; the probes would then fail, and the rules would need an
`ipBlock` for the nodes' network.

## Verify the rules

Allowed paths (all read-only):

```powershell
./scripts/demo/preflight.ps1      # probes, Prometheus targets, Alertmanager notifications, all PASS
kubectl --context kind-incidentlens -n incidentlens logs deploy/traffic-generator --tail=5   # status codes 200
```

Blocked paths: try a GET from a pod that has no permission. A timeout is the expected answer
(the packet is dropped, so there is no "connection refused"):

```powershell
# payments -> incident-manager: not allowed
kubectl --context kind-incidentlens -n incidentlens exec deploy/payments -- python -c "import urllib.request; urllib.request.urlopen('http://incident-manager:8004/health', timeout=5)"
# expected: ... TimeoutError: timed out   (or URLError: <urlopen error timed out>)

# traffic-generator -> incident-manager: not allowed (it may only call the three business services)
kubectl --context kind-incidentlens -n incidentlens exec deploy/traffic-generator -- wget -q -T 5 -O - http://incident-manager:8004/health
# expected: wget: download timed out
```

## Verified (2026-12-11)

Deploy `ca69612` (PR #44): all 11 apps Synced/Healthy, the 4 new policies plus `postgres`
active. Checked with the rules live:

**Allowed paths still work**

| Check | Result |
|---|---|
| Preflight | 44/44 PASS: probes (9 pods Ready), 21 Prometheus targets up, API-server proxy, 0 failed Alertmanager notifications |
| traffic-generator → orders | `{"status":"ok"}`; traffic generator kept sending |
| investigator → incident-manager | HTTP 200; incident-manager's log: `GET /incidents` and `GET /remediations` (every 15 s) answered 200 |
| `remediate.ps1 -List` (port-forward) | Works ("Nothing waiting") |
| Load test, 5 users for 1 min | 479 requests, **0 failures**, no alert |

**Blocked paths are blocked** (read-only GETs; a timeout means the packet was dropped)

| From → to | Result |
|---|---|
| payments → incident-manager:8004 | `URLError: <urlopen error timed out>` |
| traffic-generator → incident-manager:8004 | `wget: download timed out` |
| orders → remediator:8006 | `URLError: <urlopen error timed out>` |
| temporary unlabelled pod → orders:8001 | `blocked: <urlopen error timed out>` (pod deleted afterwards) |

**End-to-end drill** (`chaos.ps1 -Scenario bad-image` on orders, T0 = 10:32:43 UTC): every hop
of the chain crosses a rule (Alertmanager → incident-manager, investigator → incident-manager,
remediator → incident-manager).

| Time (UTC) | Step |
|---|---|
| 10:32:43 | Fault injected (T0) |
| 10:36:19 | `IncidentLensImagePullFailure` → incident `062ccf10` opened by the Alertmanager webhook (sev4) |
| 10:37:16 | RCA #13 attached by the investigator: **`bad_image`, 90 %** |
| 10:37:31 | Proposal #6 (`sync_app` orders) made automatically by the remediator (dry-run: nobody approved it) |
| 10:38:09 | Drill stopped (`-Action Stop`): Argo CD resumed, orders back on its Git image |
| 10:39:49 | Incident auto-resolved (all alerts cleared); proposal #6 **expired** ("the incident is resolved") |

The drill incident is kept in the statistics, like earlier drills (18 incidents, 6 excluded).

## Change a rule

1. Edit the file in `deploy/network/` (or add a label to an existing `from` list).
2. Check it with the API server without saving anything:
   `kubectl --context kind-incidentlens apply --dry-run=server -n incidentlens -f deploy/network/`
3. Pull request → merge → Argo CD applies it (manual `kubectl` changes are undone by self-heal).

A new pod that must **receive** connections needs a rule here, or it will be unreachable.
A new pod that only makes outgoing connections needs nothing, but its *target* may need it
in its `from` list.

## Emergency: turn the rules off

If the rules block something important and a pull request would take too long:

```powershell
# 1. Stop Argo CD from putting the rules back (self-heal), for this app only.
kubectl --context kind-incidentlens -n argocd patch application network-policies --type merge --patch-file deploy/argocd/pause-sync.yaml
# 2. Delete only the default deny: every pod accepts connections again (the database rule stays).
kubectl --context kind-incidentlens -n incidentlens delete networkpolicy default-deny-ingress
```

Then fix the rule in Git, and resume the app with
`kubectl --context kind-incidentlens -n argocd patch application network-policies --type merge --patch-file deploy/argocd/sync-now.yaml`
([gitops.md](gitops.md#pause-an-app-drills-incidents)). The permanent way back is `git revert`
of the pull request: Argo CD then deletes the policies (`prune: true`).

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| A call between two pods hangs, then `timed out` | No rule allows it (that is the rules working) | If the call is really needed, add the caller to the target's `from` list |
| Prometheus target `down` with `context deadline exceeded` | The service is missing from the Prometheus allow rule | Add it (the namespace + pod selector pair) |
| Alertmanager `failed notifications` for the incident webhook | The incident-manager rule no longer allows Alertmanager | Check `incident-manager.yaml`: Alertmanager's pod label is `app.kubernetes.io/name: alertmanager` |
| Every pod becomes not Ready after a cluster change | The network plugin blocks node traffic (not kindnet) | Allow the nodes' network with an `ipBlock` (see "What is not affected") |
| A rule seems to have no effect | The network plugin doesn't enforce NetworkPolicies | Test a blocked path as above (kindnet, the plugin of this cluster, enforces them) |
