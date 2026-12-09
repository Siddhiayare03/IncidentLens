# Deploying IncidentLens with Helm

Helm packages the services (orders, payments, inventory, incident-manager) as one shared chart. This guide explains the chart and Helm's commands.

> **Since Milestone 3.3 the services are deployed by Argo CD, not by `helm upgrade`** ([gitops.md](gitops.md)). Argo CD renders this same chart with the same values files. Use the commands below to understand and test the chart (`helm template`, `helm lint`) or on a cluster without Argo CD. Running `helm upgrade` on the services while Argo CD manages them creates a competing Helm release, and Argo CD undoes its changes. Helm still installs the monitoring tools and Argo CD itself.

## Concepts in plain English

| Term | Meaning |
|---|---|
| **Chart** | A folder of Kubernetes YAML *templates* with blanks to fill in, such as `{{ .Values.port }}` |
| **Values** | The settings that fill in those blanks. `values.yaml` in the chart holds the defaults; a values file per service overrides them |
| **Release** | One installed copy of a chart, with a name (e.g. `orders`) |
| **Revision** | A numbered snapshot of a release. Every install, upgrade or rollback creates a new one, so you can always go back |

## Why one chart for all services

The services need the same kind of Kubernetes objects (a Deployment and a Service) with the same probes, limits and security settings. Only the **name, image and port** differ. So there is one shared chart, installed once per service:

```
deploy/helm/incidentlens-service/   +  values/orders.yaml     →  release "orders"
                                    +  values/payments.yaml   →  release "payments"
                                    +  values/inventory.yaml  →  release "inventory"
                                    +  values/incident-manager.yaml → release "incident-manager"
```

- A change to the chart (e.g. a new memory limit) applies to every service, so it can't be forgotten in one of them.
- Each service is still its **own release**, so you can upgrade or roll back Payments without touching Orders.

### Optional features (off by default)

Added for incident-manager in Milestone 4.2. Services that don't set them render exactly as before.

| Value | What it does | Example (`values/incident-manager.yaml`) |
|---|---|---|
| `secretEnv` | Environment variables read from a Kubernetes Secret (`secretKeyRef`), so passwords never appear in Git or in the Deployment | `DATABASE_PASSWORD: {secretName: postgres-credentials, key: app-password}` |
| `migrations.enabled` + `migrations.command` | An **init container**: runs `command` with the same image, environment and security settings **before** the app starts. The app starts only if it succeeds | `command: ["python", "-m", "app.migrate"]` |

Added in Milestone 5.1 (chart 0.6.0), for the [investigator](investigator.md):

| Value | What it does | Example (`values/investigator.yaml`) |
|---|---|---|
| `serviceAccount.create` | Creates a ServiceAccount (the pod's identity for the Kubernetes API) named after the release | `true` |
| `serviceAccount.automountToken` | Puts the API token into the pod. **Default `false` for every service**: a pod that never calls the Kubernetes API shouldn't carry a token an attacker could steal. Chart 0.6.0 therefore restarts every service once | `true` |
| `rbac.rules` | A **Role** (this namespace only, never cluster-wide) with these rules, bound to the ServiceAccount. Keep it read-only | `get`, `list` on pods, events, deployments, replicasets, statefulsets |

Added in Milestone 5.4 (chart 0.7.0):

| Value | What it does | Example (`values/investigator.yaml`) |
|---|---|---|
| `secretEnv.<NAME>.optional` | `true`: the pod starts even if the Secret doesn't exist; the variable is then simply not set. Only for features that can be switched off; a required password must stay required, so a missing Secret is noticed at once | `DISCORD_WEBHOOK_URL: {secretName: investigator-discord, key: webhook-url, optional: true}` |

Chart 0.7.0 renders exactly the same objects as 0.6.0 for every service that doesn't use the new value, apart from the `helm.sh/chart` label (checked with `helm template` before and after). That label is on the pods, so each service restarts once.

Added in C4a (chart 0.8.0), for the [remediator](remediation.md):

| Value | What it does | Example (`values/remediator.yaml`) |
|---|---|---|
| `rbac.otherNamespaces` | A map of namespace → rules. For each, a Role **in that namespace** plus a RoleBinding to this release's ServiceAccount. Still never cluster-wide, and still pinned with `resourceNames` where possible | `argocd: [{apiGroups: [argoproj.io], resources: [applications], resourceNames: [orders, payments, inventory], verbs: [get]}]` |

The default is `{}`, so chart 0.8.0 renders the same objects as 0.7.0 for every other service, apart from the `helm.sh/chart` label. Each service therefore restarts once.

## Files

| File | Purpose |
|---|---|
| `deploy/helm/incidentlens-service/Chart.yaml` | Chart name, chart version and default app version |
| `deploy/helm/incidentlens-service/values.yaml` | Defaults shared by every service: 1 replica, resources, probes, security, `LOG_LEVEL` |
| `deploy/helm/incidentlens-service/templates/_helpers.tpl` | Reusable snippets: the resource name, standard labels and the container environment (`env` + `secretEnv`) |
| `deploy/helm/incidentlens-service/templates/deployment.yaml` | Template for the Deployment |
| `deploy/helm/incidentlens-service/templates/service.yaml` | Template for the Service |
| `deploy/helm/incidentlens-service/templates/servicemonitor.yaml` | Tells Prometheus to scrape the service's `/metrics` every 30 s. Switch off with `metrics.enabled: false` |
| `deploy/helm/incidentlens-service/templates/NOTES.txt` | Message printed after install (the port-forward command) |
| `deploy/helm/values/<service>.yaml` | What is different for one service: image name, tag and port (incident-manager also: database settings, `secretEnv`, `migrations`) |

## Install or update all services

The chart creates a **ServiceMonitor**, which needs the monitoring stack to be installed first ([observability.md](observability.md)). Without it, add `--set metrics.enabled=false` to each command.

Run these from the `IncidentLens` folder:

```powershell
helm upgrade --install orders    deploy/helm/incidentlens-service -f deploy/helm/values/orders.yaml    -n incidentlens --create-namespace --kube-context kind-incidentlens --wait
helm upgrade --install payments  deploy/helm/incidentlens-service -f deploy/helm/values/payments.yaml  -n incidentlens --create-namespace --kube-context kind-incidentlens --wait
helm upgrade --install inventory deploy/helm/incidentlens-service -f deploy/helm/values/inventory.yaml -n incidentlens --create-namespace --kube-context kind-incidentlens --wait
```

What each part does:
- `upgrade --install`: install the release if it doesn't exist, otherwise upgrade it. One command for both cases.
- `orders`: the release name. It also becomes the Deployment and Service name.
- `-f deploy/helm/values/orders.yaml`: use this service's settings on top of the chart defaults.
- `-n incidentlens --create-namespace`: put it in the `incidentlens` namespace, creating it if needed.
- `--kube-context kind-incidentlens`: only ever talk to the local cluster.
- `--wait`: don't finish until the pods are ready, so a broken deployment is reported as a failure.

Expected output (shortened):

```
Release "orders" does not exist. Installing it now.
NAME: orders
NAMESPACE: incidentlens
STATUS: deployed
REVISION: 1
```

## See what is installed

```powershell
helm list -n incidentlens --kube-context kind-incidentlens
```

```
NAME       NAMESPACE     REVISION  STATUS    CHART                       APP VERSION
inventory  incidentlens  1         deployed  incidentlens-service-0.4.0  0.5.0
orders     incidentlens  1         deployed  incidentlens-service-0.4.0  0.5.0
payments   incidentlens  1         deployed  incidentlens-service-0.4.0  0.5.0
```

## Change a setting

**Permanent change:** edit the values file (e.g. add `env: { LOG_LEVEL: DEBUG }` to `values/orders.yaml`, or change `tag:`), then run the same `helm upgrade --install` command again.

**One-off test:** override on the command line with `--set`:

```powershell
helm upgrade orders deploy/helm/incidentlens-service -f deploy/helm/values/orders.yaml --set env.LOG_LEVEL=DEBUG -n incidentlens --kube-context kind-incidentlens --wait
```

The next upgrade *without* `--set` puts the value back, so prefer editing the values file for real changes; Git then records them.

## Roll back

```powershell
helm history orders -n incidentlens --kube-context kind-incidentlens
helm rollback orders 1 -n incidentlens --kube-context kind-incidentlens --wait
```

Expected history after one upgrade and a rollback:

```
REVISION  STATUS      DESCRIPTION
1         superseded  Install complete
2         superseded  Upgrade complete
3         deployed    Rollback to 1
```

A rollback doesn't delete history: it creates a **new** revision (3) that is a copy of the old one (1).

## Deploy a new version of a service

CI builds and publishes the image ([ci-cd.md](ci-cd.md#images-and-tags)); you only change the tag:

```powershell
# edit deploy/helm/values/orders.yaml -> tag: "sha-1a2b3c4" (a commit on main) or "0.6.0" (a release)
helm upgrade --install orders deploy/helm/incidentlens-service -f deploy/helm/values/orders.yaml -n incidentlens --kube-context kind-incidentlens --wait
```

Always use a **new tag**. Kubernetes won't fetch a changed image under a tag it already has.

## Check the chart without installing

```powershell
helm lint deploy/helm/incidentlens-service -f deploy/helm/values/orders.yaml
helm template orders deploy/helm/incidentlens-service -f deploy/helm/values/orders.yaml
```

- `lint` checks the chart for mistakes.
- `template` prints the final YAML Helm would send to Kubernetes. It's the best way to understand or debug a template.

## Uninstall

```powershell
helm uninstall orders -n incidentlens --kube-context kind-incidentlens
```

This removes the Deployment and Service for that release. Repeat for `payments` and `inventory`.

## Troubleshooting

| Problem | Cause | Fix |
|---|---|---|
| `image.repository must be set in the service's values file` | Installed without `-f deploy/helm/values/<service>.yaml` | Add the `-f` option |
| `UPGRADE FAILED: context deadline exceeded` | `--wait` timed out because the pod never became ready | `kubectl --context kind-incidentlens -n incidentlens get pods` and `describe pod` to find out why (often `ErrImagePull`: the image wasn't loaded into kind) |
| `... exists and cannot be imported into the current release` | A Deployment/Service with that name was created outside Helm (e.g. with `kubectl apply`) | Delete it with `kubectl delete deployment,service <name> -n incidentlens`, then install again |
| `no matches for kind "ServiceMonitor"` | The monitoring stack isn't installed | Install it ([observability.md](observability.md)) or add `--set metrics.enabled=false` |
| `Error: release: not found` | Wrong release name or namespace | `helm list -A --kube-context kind-incidentlens` shows every release |
| `parse error` / `YAML parse error` | Wrong indentation in a template or values file | Run `helm template ...` to see the line, and check spaces (YAML doesn't allow tabs) |
| `another operation (install/upgrade/rollback) is in progress` | A previous Helm command was interrupted | `helm history <release> ...`, then `helm rollback <release> <last good revision>` |
