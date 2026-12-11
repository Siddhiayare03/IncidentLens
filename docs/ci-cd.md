# CI/CD: GitHub Actions

This guide covers how every change to IncidentLens is checked automatically by **GitHub Actions** before it reaches `main`, and how the container images are published.

Repository: https://github.com/Siddhiayare03/IncidentLens

Phase 3 builds this up step by step:

| Milestone | Adds |
|---|---|
| 3.1 ✅ | CI: tests, Helm checks, alert-rule tests and Docker builds on every push and pull request |
| 3.2 ✅ | Images scanned and pushed to the GitHub Container Registry (GHCR) with traceable tags |
| 3.3 ✅ | CI writes the new image tag into Git; Argo CD deploys it ([gitops.md](gitops.md)) |
| 3.4 ✅ | Alerts sent to Discord ([notifications.md](notifications.md)); CI checks the Alertmanager configuration |

## Concepts in plain English

| Term | Meaning |
|---|---|
| **CI (Continuous Integration)** | Every change is tested automatically, so problems are found minutes after a push, not days later |
| **GitHub Actions** | GitHub's built-in automation. It runs our checks on GitHub's computers |
| **Workflow** | A YAML file in `.github/workflows/` describing *when* to run (`on:`) and *what* to run (`jobs:`) |
| **Job** | A group of steps that runs on one fresh virtual machine (a **runner**). Jobs run in parallel |
| **Step** | One command (`run:`) or one ready-made building block (`uses:`, an **action**, e.g. `actions/checkout` downloads the code) |
| **Matrix** | Runs the same job several times with different values, e.g. once per service |
| **Pull request (PR)** | A request to merge a branch into `main`. CI results appear on it, so you see ❌ or ✅ before merging |
| **Status check** | The ✅ / ❌ that a job reports on a commit or pull request |
| **Container registry** | An online store for images. Clusters download (*pull*) images from it. We use **GHCR**, GitHub's registry |
| **Image tag** | The version label after the `:` in `ghcr.io/siddhiayare03/incidentlens-orders:0.5.0` |
| **Git tag** | A permanent name for one commit, e.g. `v0.5.0`. Used to mark releases |
| **CVE** | A publicly known security vulnerability in a software package |
| **SBOM** | Software Bill of Materials: the list of every package inside an image |

## What CI checks

File: `.github/workflows/ci.yaml`. It runs on every push to `main`, every version tag (`v1.2.3`), every pull request, and on demand. Pushes to `main` that only change `deploy/helm/values/` are skipped: they are deploy settings that Argo CD applies directly, such as a [rollback](gitops.md#roll-back).

| Job | What it does | Same as locally |
|---|---|---|
| **Tests (orders / payments / inventory / incident-manager / investigator / remediator)** | Installs Python 3.12 and the service's packages, runs pytest. incident-manager's tests start a throwaway PostgreSQL container (testcontainers; the runners have Docker) | `cd services\orders; pytest` |
| **Tests (loadtest)** | pytest for the load test's own logic (`loadtest/locustfile.py`: which answers count as success, the step stages). No service is called | `cd loadtest; pytest` ([load-testing.md](load-testing.md)) |
| **Helm charts** | No chaos switch (`CHAOS_*`) in `deploy/helm/values/`; no paid AI; the remediator stays in dry-run (execution needs a new approval) and its Role gets no dangerous permission ([remediation.md](remediation.md#security)); `helm lint` + `helm template` for both charts, with each service's values | [helm.md](helm.md), [chaos.md](chaos.md#safety-rules) |
| **Alert rules (promtool)** | `promtool check rules` + `promtool test rules` for every file in the monitoring chart (alerts and [SLOs](slo.md)) | [alerts.md](alerts.md#test-the-rules-promtool) |
| **Alertmanager config (amtool)** | Takes the Alertmanager section out of `kube-prometheus-stack-values.yaml`, runs `amtool check-config` and renders the Discord message for a sample firing and resolved alert (shown on the run's Summary page) | [notifications.md](notifications.md#change-the-message) |
| **Docker image (orders / payments / inventory / incident-manager / investigator / remediator)** | Builds each image (with Debian's security updates), scans it with Trivy (fails on CRITICAL or fixable HIGH), and (only on `main` and version tags) pushes it to GHCR. Runs after the checks above pass | `docker build services\orders` |
| **Deploy (update image tags in Git)** | Only on `main`, after the images are pushed: sets `tag: "sha-<commit>"` in `deploy/helm/values/*.yaml` and pushes that commit as `github-actions[bot]`. Argo CD deploys it ([gitops.md](gitops.md)) | – |

That is 16 jobs on a pull request (10 checks in parallel: 7 test jobs, Helm, alert rules, Alertmanager; then the 6 image jobs) and 17 on `main` (plus Deploy). A run takes about 2–3 minutes.

Design notes:

- **Least privilege:** `permissions: contents: read` for every job; only the Docker image job also gets `packages: write` (push images) and only the Deploy job gets `contents: write` (push the tag commit).
- **No stored secrets:** pushing to GHCR uses `GITHUB_TOKEN`, a token GitHub creates for each run and throws away afterwards.
- **Images only from checked code:** the image jobs `need` the test, Helm and alert-rule jobs, so a failing test means no image.
- **Pinned tool versions** (Python 3.12, Helm v4.2.2, Prometheus v3.16.0, Alertmanager v0.35.1) match the development PC, so "works on my machine" also means "works in CI".
- **Caching:** pip packages and Docker layers are cached between runs, so later runs are faster.
- **`fail-fast: false`:** if one service's tests fail, the others still finish, so you see every problem at once.
- **Remediation guards** (C4), in the Helm job:
  - No `REMEDIATION_MODE: "execute"` anywhere in `deploy/helm/values/` (comment lines are ignored). Execution (C4b-2) changes this guard in a separately approved review.
  - `scripts/ci/check-remediation-rbac.py` parses the YAML and fails if the permissions around remediation are wider than reviewed ([remediation.md](remediation.md#permissions)):
    - the remediator's Roles may only read, plus `patch` on exactly the orders/payments/inventory Deployments;
    - nowhere Secrets, exec, wildcards, create, delete, escalate, bind or impersonate;
    - no token in plain `env`;
    - the investigator's Role is read-only;
    - the admission policy exists, fails closed and denies;
    - the Argo CD account is API-key only, with exactly the three sync permissions and an empty default role.
  - Run it locally: `python scripts/ci/check-remediation-rbac.py .`
- **`concurrency`:** on a pull request, a new push cancels the old, now outdated run. On `main` and tags every run finishes, so every commit gets its image.

### Image tags exist

File: `.github/workflows/image-tags.yaml`, a separate small workflow. It runs on pull requests and pushes to `main` that change `deploy/helm/values/`, and on demand. It runs [`scripts/ci/check-image-tags.sh`](../scripts/ci/check-image-tags.sh), which reads `repository` and `tag` from every values file and asks GHCR whether that image exists (`docker manifest inspect`; the packages are public, so no login).

Why: Argo CD deploys whatever tag Git says. A tag that was never pushed (a typo, a commit that was only built on a branch, a revert to an image that is gone) used to show up only in the cluster, as `ImagePullFailure` (the [4.4 drill](postmortems/2026-12-06-orders-bad-image.md)). Now the pull request turns red first. It is a separate workflow because `ci.yaml` deliberately skips values-only pushes (see above), which are exactly the changes that can point at a missing image. The Deploy job's own commits don't start it, but their images were pushed by the same run a minute earlier.

Run it locally (Git Bash, Docker Desktop running):

```powershell
bash scripts/ci/check-image-tags.sh
```

Expected output: one `OK  ghcr.io/siddhiayare03/incidentlens-<service>:sha-...` line per service and `Checked N image tag(s).` A missing tag prints `MISSING ...` and the exit code is 1.

**A brand-new service** has no image until its first merge to `main` builds one. Its values file may contain the line `# image-tags-check: skip until the first image is built`: the check then prints `SKIPPED` for that file (and a notice on the run). The pull request that deploys the service (adds its Argo CD app) removes the line, so from then on its tag is checked like every other. Used for the investigator in [Milestone 5.1](investigator.md) and the remediator in [C4a](remediation.md).

It is **not** a required check on purpose: it only runs when a values file changes, and GitHub keeps waiting for a required check that a `paths:` filter skipped, which would block every other pull request.

## Images and tags

CI publishes one image per service:

| Service | Image |
|---|---|
| Orders | `ghcr.io/siddhiayare03/incidentlens-orders` |
| Payments | `ghcr.io/siddhiayare03/incidentlens-payments` |
| Inventory | `ghcr.io/siddhiayare03/incidentlens-inventory` |
| Incident Manager | `ghcr.io/siddhiayare03/incidentlens-incident-manager` |

They are listed on the repository page under **Packages**, with all their tags.

| Event | Pushed? | Tags | Example |
|---|---|---|---|
| Pull request | No (build and scan only) | – | – |
| Push to `main` (e.g. a merged pull request) | Yes | `sha-<first 7 characters of the commit>` | `sha-d9910fa` |
| Git tag `v1.2.3` | Yes | `1.2.3` and `sha-…` | `0.5.0` |

- **`sha-…` tags** say exactly which commit is inside an image: `git show d9910fa` shows the code. Argo CD deploys these from Milestone 3.3.
- **Version tags** are for releases people talk about ("payments 0.5.0").
- **There is no `latest` tag, on purpose.** "latest" silently points to a different image after every build, so you can't tell what is running or roll back reliably. During an incident, "which version is running?" must have an exact answer.

### Release a version

1. Make sure `service_version` in each `services/<service>/app/config.py` and `appVersion` in `deploy/helm/incidentlens-service/Chart.yaml` already say the new version, and that this is merged to `main`. **All six services carry the release's version at a release** (lockstep): between releases each service's version moves on its own, and the release pull request lines them up again (as for 1.0.0). Add the release to [CHANGELOG.md](../CHANGELOG.md) in the same pull request.
2. Tag the commit on `main` and push the tag:

```powershell
git switch main
git pull
git tag -a v0.6.0 -m "Release 0.6.0"
git push origin v0.6.0
gh run watch
```

- `git tag -a` creates an *annotated* tag (it records who tagged and when).
- CI first checks that the tag matches the version in the code. If not, it fails with `Tag v0.6.0 does not match service_version (...)` and nothing is pushed.
- Tags are meant to be permanent: don't move or reuse one. To fix a bad release, release the next version.

### Use an image

Anyone can download (pull) a public image, without logging in:

```powershell
docker pull ghcr.io/siddhiayare03/incidentlens-orders:0.5.0
docker run -d --rm --name orders -p 8001:8001 ghcr.io/siddhiayare03/incidentlens-orders:0.5.0
Invoke-RestMethod http://localhost:8001/health
docker stop orders
```

The kind cluster pulls them the same way: the values files in `deploy/helm/values/` point to GHCR. To try code that isn't pushed yet, see [kubernetes.md, step 2](kubernetes.md#2-images).

### Package visibility (once per new package)

GitHub creates new packages as **private**, even in a public repository, and has no command to change that. After an image is pushed for the first time:

Profile picture → **Your profile** → **Packages** → the package → **Package settings** → **Danger Zone** → **Change visibility** → **Public**.

Until then, the cluster fails with `ImagePullBackOff` (403 / unauthorized).

### Vulnerability scan (Trivy)

Each image job scans its image with [Trivy](https://trivy.dev) for known vulnerabilities (CVEs) rated HIGH or CRITICAL. The full report appears on the run's **Summary** page (Actions → the run → scroll down), one table per service, including findings that have no fix yet.

- Trivy runs from its official image with a pinned version (`aquasec/trivy:0.77.0`), not a third-party Action, to keep the pipeline's supply chain small.
- Run the same scan on your PC: `docker run --rm -v //var/run/docker.sock:/var/run/docker.sock aquasec/trivy:0.77.0 image --severity HIGH,CRITICAL ghcr.io/siddhiayare03/incidentlens-orders:0.5.0`

### The vulnerability gate

Since C5 (2026-12-11) the scan is also a **gate**. The image job fails on:
- **any CRITICAL** finding, with or without a fix;
- a **HIGH finding that already has a fix**.

HIGH findings without a fix (Debian hasn't released one yet) are reported but don't fail the build: nothing can be done about them except wait.

Why fixable findings never remain: every Dockerfile runs `apt-get upgrade` on top of the base image, so Debian's security updates are installed at build time. Measured on orders (2026-12-11): **56 HIGH → 47 HIGH, 0 CRITICAL**; the 9 removed were in glibc, OpenSSL and zstd, and all 47 left have no fix yet. The layer adds about 30 MB.

**The weekly refresh.** CI builds with a layer cache. So that the cache can't keep old packages forever, CI passes the current ISO week as the build argument `SECURITY_UPDATES` (e.g. `2026-W50`): each new week rebuilds the security-updates layer (and the `pip install` layer after it).

**Exceptions** go in `.trivyignore` at the repository root, one per line with an expiry date and a reason (`CVE-YYYY-NNNNN exp:YYYY-MM-DD  # reason`). Use one only for a finding that has a fix you can't take yet. Currently: none.

Check an image the way the gate does:

```powershell
docker run --rm -v //var/run/docker.sock:/var/run/docker.sock aquasec/trivy:0.77.0 image --severity CRITICAL --exit-code 1 <image>
docker run --rm -v //var/run/docker.sock:/var/run/docker.sock aquasec/trivy:0.77.0 image --severity HIGH --ignore-unfixed --exit-code 1 <image>
```

Exit code 0 means it passes. (On 2026-12-11 the deployed images without the upgrade step failed the second command; the new ones pass.)

### The base image

All six Dockerfiles start from `python:3.12-slim` **pinned by digest** (`@sha256:...`), so every build starts from exactly the same base image, and a change of base is a reviewed commit instead of a surprise.

Update it (for example when the gate fails on a fix that only a new base image has):

```powershell
docker buildx imagetools inspect python:3.12-slim    # the "Digest:" line is the new value
```

Replace the digest in all six `services/*/Dockerfile` files in one pull request. CI then builds and scans all images from the new base.

### SBOM

Pushed images carry an SBOM (list of every package inside) next to them in the registry. Read it with:

```powershell
docker buildx imagetools inspect ghcr.io/siddhiayare03/incidentlens-orders:0.5.0 --format "{{ json .SBOM }}"
```

On the package page, GitHub also lists an extra "unknown/unknown" platform for each tag: that is the SBOM attachment, not a broken image.

## The everyday workflow

```powershell
git switch -c my-change              # 1. new branch for the change
# ... edit files, run pytest locally ...
git add .
git commit -m "Describe the change"
git push -u origin my-change         # 2. send the branch to GitHub
gh pr create --fill                  # 3. open a pull request (title/body from the commit)
gh pr checks --watch                 # 4. wait for CI and watch the jobs finish
```

- `git switch -c` creates a branch and moves to it. `main` stays untouched until the pull request is merged.
- `gh pr create --fill` opens the pull request; it prints its URL.
- `gh pr checks --watch` shows each job as it finishes. Expected at the end:

```
All checks were successful
0 cancelled, 0 failing, 9 successful, 1 skipped, and 0 pending checks
```

When everything is green, merge it, either on the pull request's web page (**Merge pull request**), or:

```powershell
gh pr merge --merge --delete-branch  # merge into main, delete the branch
git switch main
git pull                             # bring the merged result to your PC
```

Merging to `main` runs CI once more, on `main` itself.

## Reading results

- **Repository page:** a ✅ or ❌ next to the latest commit; click it for the jobs.
- **Actions tab:** https://github.com/Siddhiayare03/IncidentLens/actions lists every run.
- **README badge:** shows the result of the latest run on `main`.
- **From PowerShell:**

```powershell
gh run list --limit 5                # latest runs and their result
gh run view                          # pick a run, see its jobs
gh run view --log-failed             # only the log lines of the failed steps
gh run rerun --failed                # run only the failed jobs again
```

## When CI fails

1. Find the red job: `gh run view --log-failed`, or the Actions tab → the run → the red job → the red step.
2. Reproduce it locally with the same command (table above), fix it, commit and push to the **same branch**. The pull request updates and CI runs again.

| Failing job | Usual cause | Fix |
|---|---|---|
| Tests | A test failed or a package is missing from `requirements*.txt` | Run `pytest` in that service's folder; add the missing package to its requirements file |
| Helm charts | YAML/template mistake | `helm lint deploy/helm/incidentlens-service -f deploy/helm/values/<service>.yaml` |
| Alert rules | A rule changed and its test no longer matches | Run promtool as in [alerts.md](alerts.md#test-the-rules-promtool); read the `exp:` / `got:` lines |
| Alertmanager config | A typo in the `alertmanager:` section or in `discord.tmpl` (e.g. `undefined receiver`, `function "..." not defined`) | Run the same checks locally: [notifications.md](notifications.md#change-the-message) |
| Docker image: build | A Dockerfile mistake or a package that won't install | `docker build services\<service>` |
| Docker image: `Vulnerability gate` | A CRITICAL finding, or a HIGH one with a fix the image doesn't have | Read the report in the run's Summary. Usually a new week's rebuild or a new base digest fixes it ([the gate](#the-vulnerability-gate)); otherwise a dated exception in `.trivyignore` |
| Docker image: `Check release version` | The Git tag differs from `service_version` / `appVersion` | Fix the versions in a pull request, merge, then tag the new commit with the next version |
| Docker image: `denied: permission_denied` / `403` on push | The job lacks `packages: write`, or the package belongs to another repository | Check `permissions:` in `ci.yaml`; in the package settings, under **Manage Actions access**, give this repository **Write** |
| Docker image jobs are **skipped** | A check they `need` failed | Fix the failing check first |
| Image tags exist | A values file points at a tag GHCR doesn't have (`MISSING ...`) | Use a `sha-<7>` of a commit on `main` (CI pushed it) or a release version; check with `docker manifest inspect <image>:<tag>` |
| Tests (loadtest) | The locustfile changed and its test no longer matches | `cd loadtest; pytest` |
| Job never starts / "workflow file issue" | Invalid YAML in `ci.yaml` | The Actions tab shows the line number |
| `refusing to allow an OAuth App to create or update workflow` when pushing | Your `gh` login lacks the `workflow` scope | `gh auth refresh -s workflow` |

## Cost

The repository is public, so GitHub Actions minutes are free and unlimited (on GitHub's standard runners), and GHCR storage and downloads are free for public packages. Each image is about 53 MB to download (226 MB once unpacked).
