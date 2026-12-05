# Running IncidentLens on Local Kubernetes (kind)

This guide runs the three services on a Kubernetes cluster on your own PC. Everything is local and free: no AWS is involved.

## Concepts in plain English

| Term | Meaning |
|---|---|
| **Cluster** | A group of machines (here, one Docker container) that Kubernetes manages |
| **Node** | One machine in the cluster. kind runs a node as a Docker container |
| **Pod** | The smallest unit Kubernetes runs: one (or more) containers with a shared address |
| **Deployment** | Instructions such as "always keep 1 pod of `incidentlens-orders:0.5.0` running". If the pod dies, the Deployment creates a new one |
| **Service** | A stable name and address (e.g. `orders:8001`) that always reaches the current pod, even after pods are replaced |
| **Namespace** | A separate area inside the cluster. Our services live in `incidentlens` |
| **kubectl** | The command-line tool that talks to a cluster |
| **Context** | Which cluster kubectl is talking to. Ours is `kind-incidentlens` |

## Files

| File | Purpose |
|---|---|
| `deploy/kind/kind-config.yaml` | Defines the local cluster (name `incidentlens`, 1 node) |
| `deploy/helm/incidentlens-service/` | Helm chart that creates each service's Deployment and Service (see [helm.md](helm.md)) |
| `deploy/helm/values/*.yaml` | Per-service settings: image and port |

## ⚠️ Always say which cluster

If you have ever used another cluster (for example AWS EKS), kubectl may still be pointed at it. Every command in this guide uses `--context kind-incidentlens` so it can only affect the local cluster. Check which cluster kubectl currently uses with:

```powershell
kubectl config current-context
```

## Prerequisites

- Docker Desktop running (store its disk image on a drive with plenty of free space: **Settings → Resources → Advanced → Disk image location**)
- `kind` installed: `winget install Kubernetes.kind` (open a new terminal afterwards)
- `kubectl` (included with Docker Desktop)

## 1. Create the cluster (once)

Run these from the `IncidentLens` folder:

```powershell
kind create cluster --config deploy/kind/kind-config.yaml
```

This takes about a minute. It ends with `Set kubectl context to "kind-incidentlens"`.

```powershell
kubectl --context kind-incidentlens get nodes
```

Expected output (`NotReady` for the first ~20 seconds is normal):

```
NAME                         STATUS   ROLES           AGE   VERSION
incidentlens-control-plane   Ready    control-plane   44s   v1.37.0
```

## 2. Images

Nothing to do: CI publishes the images to the GitHub Container Registry, and the values files point there (`ghcr.io/siddhiayare03/incidentlens-<service>`, tag `0.5.0`). The cluster downloads them the first time a pod starts. See [ci-cd.md](ci-cd.md#images-and-tags).

**Testing code that isn't pushed yet** (or working offline)? Build the image on your PC, copy it into the cluster with a tag of your own, pause the app in Argo CD (otherwise it puts Git's image back within seconds; [how pausing works](gitops.md#pause-an-app-drills-incidents)) and switch the image:

```powershell
docker build -t ghcr.io/siddhiayare03/incidentlens-orders:dev1 services\orders
kind load docker-image ghcr.io/siddhiayare03/incidentlens-orders:dev1 --name incidentlens
kubectl --context kind-incidentlens -n argocd patch application incidentlens-root --type merge --patch-file deploy/argocd/pause-sync.yaml
kubectl --context kind-incidentlens -n argocd patch application orders --type merge --patch-file deploy/argocd/pause-sync.yaml
kubectl --context kind-incidentlens -n incidentlens set image deployment/orders orders=ghcr.io/siddhiayare03/incidentlens-orders:dev1
```

Use a new tag (`dev2`, `dev3`...) for every build. When you're done, resume, which puts Git's version back:

```powershell
kubectl --context kind-incidentlens apply -f deploy/argocd/root-app.yaml
kubectl --context kind-incidentlens -n argocd patch application incidentlens-root --type merge --patch-file deploy/argocd/sync-now.yaml
```

The cluster can't see images in your PC's Docker, so `kind load` copies one in. Because the image is already there, Kubernetes doesn't try to download it (`pullPolicy: IfNotPresent`).

## 3. Deploy

The services are deployed by **Argo CD** from Git (GitOps). On a new cluster:

1. Install the monitoring stack ([observability.md](observability.md), "Install the monitoring stack", steps 1–2). The services' chart creates a ServiceMonitor, a Kubernetes type that only exists once the monitoring stack is installed.
2. Install Argo CD and apply the two bootstrap files ([gitops.md](gitops.md#install-once-per-cluster)):

```powershell
kubectl --context kind-incidentlens create namespace incidentlens
kubectl --context kind-incidentlens apply -f deploy/argocd/project.yaml -f deploy/argocd/root-app.yaml
```

Argo CD then deploys the three services from `deploy/helm/incidentlens-service` + `deploy/helm/values/<service>.yaml`. ([helm.md](helm.md) explains the chart; Argo CD renders it the same way `helm template` does.)

Check the pods:

```powershell
kubectl --context kind-incidentlens -n incidentlens get pods
```

Expected output (the random suffixes will differ):

```
NAME                         READY   STATUS    RESTARTS   AGE
inventory-5847877fc6-psg4d   1/1     Running   0          8s
orders-7988c897d5-2f4cs      1/1     Running   0          8s
payments-5b769b9694-nxwfd    1/1     Running   0          8s
```

`1/1` under READY means the readiness probe passed and the pod is receiving traffic.

## 4. Call a service from your PC

Services are only reachable inside the cluster. `port-forward` connects a port on your PC to one:

```powershell
kubectl --context kind-incidentlens -n incidentlens port-forward svc/orders 8001:8001
```

Leave that running. In another terminal:

```powershell
Invoke-RestMethod http://localhost:8001/health
Invoke-RestMethod http://localhost:8001/ready
```

Or open `http://localhost:8001/docs`. Press `Ctrl+C` to stop forwarding. Use `svc/payments 8002:8002` or `svc/inventory 8003:8003` for the others.

## 5. See self-healing

Delete the Orders pod, then watch Kubernetes create a replacement:

```powershell
kubectl --context kind-incidentlens -n incidentlens delete pod -l app.kubernetes.io/instance=orders
kubectl --context kind-incidentlens -n incidentlens get pods -w
```

A new pod with a different name appears and becomes `1/1 Running` within a few seconds. Press `Ctrl+C` to stop watching. Any orders you created are gone, because the data lived in the old pod's memory. This is expected until Phase 4 adds a database.

## Useful commands

| Command (add `--context kind-incidentlens -n incidentlens`) | What it shows |
|---|---|
| `kubectl get pods` | Pod status and restart counts |
| `kubectl describe pod <name>` | Full details, including **Events** at the bottom (why a pod failed) |
| `kubectl logs deploy/orders` | The service's log output (add `-f` to follow it live) |
| `kubectl rollout restart deploy/orders` | Restart a service with fresh pods |

## What the Deployment settings do

These are the defaults in `deploy/helm/incidentlens-service/values.yaml`, shared by all three services.

- **`replicas: 1`**: one pod per service. Each pod keeps its own in-memory data, so two pods would hold different orders. Running more copies needs the shared database from Phase 4.
- **Liveness probe (`/health`)**: checked every 10 s. After 3 failures in a row, Kubernetes **restarts** the container.
- **Readiness probe (`/ready`)**: checked every 5 s. While it fails, the pod gets **no traffic**, but it is not restarted.
- **Resources**: each container is guaranteed 5% of a CPU core and 64 MiB of memory (*requests*), and may use at most 25% of a core and 128 MiB (*limits*). Using more memory than the limit gets the container killed (`OOMKilled`); hitting the CPU limit slows it down (*throttling*). Phase 4 tests both of these on purpose.
- **Security**: runs as user 10001 (not root), cannot gain extra privileges, has a read-only filesystem, and all Linux capabilities (special permissions) are removed.

## Updating a service

Merge the code change through a pull request. CI builds a new image and writes its tag into the values file; Argo CD deploys it ([gitops.md](gitops.md#deploy-a-change)).

Every image gets a **new tag**. Reusing a tag doesn't work reliably, because Kubernetes thinks it already has that image.

## Stop or delete the cluster

```powershell
kind delete cluster --name incidentlens
```

This deletes the cluster and everything in it. Your files and Docker images are not affected, and you can recreate it with step 1.

## Troubleshooting

| Problem | Cause | Fix |
|---|---|---|
| `ErrImagePull` / `ImagePullBackOff` | The tag doesn't exist in GHCR (check the repository's **Packages**), the package is private, or a locally built tag wasn't loaded into kind | Use a published tag; make the package public ([ci-cd.md](ci-cd.md#images-and-tags)); or run `kind load docker-image ...` with the exact tag |
| `CrashLoopBackOff` | The container starts and then exits | `kubectl logs <pod> --previous` shows the error (e.g. an invalid `LOG_LEVEL`) |
| `OOMKilled` in `describe pod` | The container used more than 128 MiB | Increase `limits.memory`, or find the memory leak |
| Pod `0/1 READY` | The readiness probe is failing | `kubectl describe pod <name>` → check the Events section |
| `context was not found ... kind-incidentlens` | The cluster doesn't exist | Run step 1 |
| `input/output error` / `no space left on device` while creating the cluster | The disk holding Docker's data is full | Free space, or move Docker's disk image to another drive (see Prerequisites) |
| `port-forward`: `address already in use` | A local `uvicorn` or an earlier port-forward is using that port | Stop it, or forward to a different local port, e.g. `9001:8001` |
| `kind` is not recognized | The terminal was opened before kind was installed | Open a new terminal |
