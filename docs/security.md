# Security

How IncidentLens is protected, where each protection is enforced and checked, and what is
**not** protected yet. This page is the overview: each section links to the guide with the
details. Everything here describes the local kind cluster (`kind-incidentlens`); nothing runs
in a cloud account.

## What we protect, and from what

| Asset | Why it matters |
|---|---|
| The cluster and the running services | IncidentLens can change Deployments (the remediator) |
| Incident data (PostgreSQL) | The record of what happened, used for MTTR and postmortems |
| The power to remediate | A wrong or forged approval would change production-like workloads |
| Secrets and tokens | Each one unlocks one of the above |

| Threat | Main defences (sections below) |
|---|---|
| A compromised pod (bug or vulnerable library) | Non-root, read-only pods; no Kubernetes token unless needed; network rules |
| A leaked token | One token per purpose, each able to do one thing; rotation guides |
| A vulnerable or malicious dependency or base image | Pinned versions and digest, weekly security updates, the Trivy gate |
| Text in logs or alerts that tries to steer the AI (prompt injection) | The AI only gives a second opinion, never acts, and must cite evidence |
| A human mistake (wrong approval, hand change in the cluster) | Pre-checks, expiry, cooldown, rate limit, dry-run, drift checks, self-heal |

## The layers

### 1. Supply chain: code, dependencies, images, CI

| Measure | Where | Checked by |
|---|---|---|
| Python dependencies pinned to exact versions (`==`) | `services/*/requirements.txt` | CI installs exactly these |
| Base image pinned by digest (`python:3.12-slim@sha256:…`), Debian security updates installed at build time, rebuilt at least weekly | `services/*/Dockerfile` | CI's `SECURITY_UPDATES` build argument (the ISO week) |
| Vulnerability gate: the build fails on any CRITICAL finding, and on a HIGH finding that has a fix | `.github/workflows/ci.yaml`, `.trivyignore` | Every CI run ([ci-cd.md](ci-cd.md#the-vulnerability-gate)) |
| CI has the fewest permissions: `contents: read` by default; `packages: write` only for the image push; `contents: write` only for the deploy commit | `.github/workflows/*.yaml` | GitHub enforces the token's scope |
| Images only from code that passed the tests, pushed only from `main` and release tags | CI | [ci-cd.md](ci-cd.md) |
| Guards in CI: no `CHAOS_*` settings, no paid AI, no `REMEDIATION_MODE=execute` in `deploy/helm/values/` | `ci.yaml` | Every CI run |

### 2. Secrets

| Measure | Where |
|---|---|
| Never in Git: `.env`, `.env.*` and `secrets/` are ignored; only `.env.example` files with placeholders are committed | `.gitignore` |
| Created by hand in the cluster, from a PowerShell function that never shows the value | Each guide (table below) |
| Read by the services as `SecretStr` (Pydantic): not printed in logs, errors or `repr` | `services/*/app/config.py` |
| Tokens are compared in constant time | incident-manager |
| Checked by **name** only: the preflight lists Secret names, never reads values | `scripts/demo/preflight.ps1` |
| A Secret that holds the wrong thing is rejected (for example the Argo CD token must look like a JWT), with a message that doesn't repeat the value | remediator 0.2.1+ |
| Tests check that no token or webhook URL appears in reports, logs or Discord messages | investigator and remediator tests |

### 3. Pods

Every IncidentLens pod (the 6 services, Postgres, the traffic generator, the Jobs):

| Setting | Effect |
|---|---|
| `runAsNonRoot: true`, a fixed user (10001 for the services) | A break-in doesn't get root inside the container |
| `readOnlyRootFilesystem: true` (services, traffic generator, load test) | Nothing can be written into the image's files; only an explicit `/tmp` volume |
| `capabilities: drop: ["ALL"]`, `allowPrivilegeEscalation: false` | No special Linux powers, and no way to gain them |
| `seccompProfile: RuntimeDefault` | Dangerous system calls are blocked |
| `automountServiceAccountToken: false` by default | Pods get **no** Kubernetes API token; only the investigator and the remediator turn it on |
| No privileged containers, no host network, no host paths | |

Where: `deploy/helm/incidentlens-service/values.yaml` and the plain manifests in `deploy/`.
See [kubernetes.md](kubernetes.md) and [helm.md](helm.md).

### 4. Kubernetes access (RBAC)

| Identity | May do | Can't do | Details |
|---|---|---|---|
| investigator | `get`, `list` on pods, events, Deployments, ReplicaSets, StatefulSets in `incidentlens` | Any write; Secrets, ConfigMaps, `pods/log`, `pods/exec`; any other namespace | [investigator.md](investigator.md#security) |
| remediator | `get` and `patch` on exactly orders, payments, inventory (by name); `list` pods; `get` the three Argo CD Applications | Create, delete, scale; any other Deployment; Secrets | [remediation.md](remediation.md#permissions) |
| remediator, second guard | An **admission policy** lets its patch change only the `restartedAt` annotation | Change the image, replicas, env or anything else, even with RBAC allowing `patch` | [remediation.md](remediation.md#the-admission-policy) |
| All other services | Nothing (no token) | | |

Roles, not ClusterRoles: none of these identities can see `monitoring`, `argocd` (except the
three Applications) or `kube-system`. CI checks the exact rules (`scripts/ci/check-remediation-rbac.py`).

### 5. Network

Every pod in `incidentlens` refuses incoming connections from other pods unless a rule allows
it (ingress default-deny). Allowed: the traffic and load-test pods to the three business
services, the investigator, remediator and Alertmanager to incident-manager, Prometheus to
`/metrics`, and the database clients to Postgres. Verified with blocked-path tests and a drill.
See [network.md](network.md).

### 6. APIs: one token per purpose

| Token (Secret) | Lets its holder | Held by |
|---|---|---|
| `incident-manager-webhook` | Send alerts to `/webhooks/alertmanager` | Alertmanager, incident-manager |
| `investigator-rca-token` | Attach an RCA report to an incident (nothing else) | investigator, incident-manager |
| `remediator-token` | Propose (as `auto`), claim, report results | remediator, incident-manager |
| `remediation-approval-token` | Approve, reject, propose (as `manual`) | incident-manager, and `remediate.ps1` on your PC; **no other pod** |

A compromised remediator can propose a fix, but never approve one.

### 7. The AI

| Rule | How |
|---|---|
| Read-only | The investigator's Role has no write; its only write is storing an RCA report |
| Never in the execution path | The remediator has no LLM client and doesn't use the investigator's code (a test checks both). It acts only on a fixed allowlist |
| Must cite evidence | The guard drops any AI claim without a valid evidence reference; the conclusion stays the rule-based one ([investigator.md](investigator.md#the-guard-no-citation-no-claim)) |
| Prompt injection | Evidence is fenced and marked as data, not instructions ([investigator.md](investigator.md#ai-second-opinion-53)) |
| No data leaves | The cluster runs the offline `fake` provider. A paid model is built in but **not approved**; CI refuses it |
| Secrets hidden first | Secret-looking values are masked before any AI request is built |

### 8. Remediation

| Control | Details |
|---|---|
| Allowlist: `restart_deployment` and `sync_app`, on orders, payments, inventory only | [remediation.md](remediation.md#what-it-may-do-the-allowlist) |
| A person approves every action; an approval expires after 15 minutes; a proposal expires when its incident resolves | [remediation.md](remediation.md) |
| Pre-checks before acting, recovery check after; 10-minute cooldown per target; at most 5 actions per hour | |
| Audit log: append-only, every step with actor and time | [remediation.md](remediation.md#the-audit-log) |
| `REMEDIATION_MODE=dry-run`: approved actions are checked and reported, never applied. CI refuses `execute` | Execution was switched on only for the two approved C4b-2 tests |
| The Argo CD account `remediator` is **disabled** except during an approved live test; its token was revoked afterwards | [remediation.md](remediation.md#the-argo-cd-account-disabled-by-default) |
| Emergency stop: one command scales the remediator to 0 and disables the Argo CD account | [remediation.md](remediation.md#emergency-stop) |

### 9. GitOps and drift

| Control | Details |
|---|---|
| Git is the only way to change the apps: Argo CD self-heal undoes manual `kubectl` changes | [gitops.md](gitops.md) |
| The AppProject allows only this repository, the namespaces `incidentlens` and `monitoring`, and no cluster-wide objects | `deploy/argocd/project.yaml` |
| The two things applied by hand (the admission policy, Argo CD's own settings) are compared with Git by the preflight; a difference is a FAIL | [remediation.md](remediation.md#the-admission-policy), [gitops.md](gitops.md#1-argo-cd) |

## Secrets inventory

Names and keys only. Each is created once per cluster, following its guide.

| Secret (namespace) | Key | Used by | Create / rotate |
|---|---|---|---|
| `postgres-credentials` (incidentlens) | `postgres-password`, `app-password` | Postgres, incident-manager, provisioning Job | [database.md](database.md#create-the-passwords-once-per-cluster), [change](database.md#change-a-password) |
| `orders-db-credentials` (incidentlens) | `password` | orders, provisioning Job | [database.md](database.md#the-orders-password-milestone-45) |
| `incident-manager-webhook` (incidentlens **and** monitoring, same value) | `token` | incident-manager, Alertmanager | [incident-manager.md](incident-manager.md#create-the-webhook-token-once-per-cluster) |
| `investigator-rca-token` (incidentlens) | `token` | investigator, incident-manager | [investigator.md](investigator.md#create-the-rca-token-once-per-cluster) |
| `investigator-discord` (incidentlens, optional) | `webhook-url` | investigator | [investigator.md](investigator.md#discord-messages) |
| `remediator-token`, `remediation-approval-token` (incidentlens, optional) | `token` | see "one token per purpose" | [remediation.md](remediation.md#setup-once-per-cluster) |
| `remediator-argocd-token` (incidentlens) | `token` | remediator (`sync_app`) | **Absent on purpose**; only for an approved live test ([remediation.md](remediation.md#the-argo-cd-token-c4b-for-sync_app)) |
| `alertmanager-discord` (monitoring) | `webhook-url` | Alertmanager | [notifications.md](notifications.md#1-create-the-discord-webhook-and-the-secret), [replace](notifications.md#replace-the-webhook-url-if-it-leaked) |
| `grafana-admin` (monitoring) | `admin-user`, `admin-password` | Grafana | [observability.md](observability.md#1-create-the-namespace-and-the-grafana-admin-password) |

The other Secrets in `monitoring` and `argocd` are created by the Helm charts themselves
(Prometheus and Alertmanager configuration, Argo CD's server key and admin password).

## Check it yourself

All read-only.

```powershell
# Everything at once: pods, permissions guard, dry-run mode, Argo CD account, drift, Secret names.
./scripts/demo/preflight.ps1

# What may the investigator and the remediator do? (expected: yes, no, no, no)
$sa = 'system:serviceaccount:incidentlens:investigator'
kubectl --context kind-incidentlens auth can-i list pods -n incidentlens --as $sa
kubectl --context kind-incidentlens auth can-i get secrets -n incidentlens --as $sa
$sa = 'system:serviceaccount:incidentlens:remediator'
kubectl --context kind-incidentlens auth can-i patch deployment/incident-manager -n incidentlens --as $sa
kubectl --context kind-incidentlens auth can-i delete deployment/orders -n incidentlens --as $sa

# Are the permission files exactly as reviewed? (CI runs the same; expected exit code 0)
python scripts/ci/check-remediation-rbac.py

# Is a connection that no rule allows really blocked? (expected: timed out)
kubectl --context kind-incidentlens -n incidentlens exec deploy/payments -- python -c "import urllib.request; urllib.request.urlopen('http://incident-manager:8004/health', timeout=5)"
```

## If a secret leaks

1. **Replace it** with its guide in the inventory above (each has a "Rotate" or "Change"
   step), then restart the pods that use it on **both** sides. The services read Secrets when
   they start, so the old value keeps working until that restart.
2. **The approval token** leaked: rotate it first. Until then, an attacker could approve
   proposals; the remediator is in dry-run, so an approval changes nothing.
3. **A Discord webhook URL** leaked: delete the webhook in Discord (that kills the URL), then
   create a new one ([notifications.md](notifications.md#replace-the-webhook-url-if-it-leaked)).
4. **Something is acting wrongly**: emergency stop first, investigate second
   ([remediation.md](remediation.md#emergency-stop)).
5. **A secret was committed to Git**: treat it as leaked even after deleting the commit
   (GitHub and clones keep it). Rotate it.

## Known limitations

Accepted for a local learning project; each is a possible next step.

| Gap | Risk | Next step |
|---|---|---|
| No encryption between pods (plain HTTP, including the Argo CD token to `argocd-server`) | Someone who can read pod traffic on the node sees tokens | TLS or a service mesh (mTLS) |
| Outgoing traffic is not restricted | A compromised pod can reach the internet and any service | Egress NetworkPolicies (only Discord, monitoring, the API server) |
| GitHub Actions are pinned to a version tag (`@v7`), not a commit SHA | A tag can be moved to different code | Pin to SHAs and let a bot update them |
| No automatic dependency updates (no Dependabot) | New fixes arrive only when someone bumps a version | Dependabot for pip, Docker and Actions |
| Images are not signed and have no SBOM | Can't prove an image came from this CI | Sign with cosign, attach an SBOM |
| 47 HIGH findings without a fix in the base image | Waiting for Debian to ship fixes; the weekly rebuild picks them up | Watch the CI report; a slimmer base image |
| **`main` has no branch protection** | A direct push skips review and CI | A ruleset requiring a PR and green CI, with a bypass for the deploy job (it pushes the `Deploy sha-…` commits) |
| Tokens are rotated by hand and don't expire (except Argo CD tokens) | A leaked token works until someone notices | Short-lived tokens, or a secret manager |
| Argo CD's `argocd-initial-admin-secret` still exists | Anyone who can read Secrets in `argocd` gets the admin password | Change the admin password and delete that Secret |
| One local node; the kind cluster's API is reachable from this PC only | Not a production setup | Covered by the (postponed) AWS plan |

Report a security problem: see [SECURITY.md](../SECURITY.md).
