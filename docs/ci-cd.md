# CI/CD: GitHub Actions

This guide covers how every change to IncidentLens is checked automatically by **GitHub Actions** before it reaches `main`.

Repository: https://github.com/Siddhiayare03/IncidentLens

Phase 3 builds this up step by step:

| Milestone | Adds |
|---|---|
| **3.1 (this page)** | CI: tests, Helm checks, alert-rule tests and Docker builds on every push and pull request |
| 3.2 | Images pushed to the GitHub Container Registry (GHCR) with version tags |
| 3.3 | Argo CD deploys from Git (GitOps) |
| 3.4 | Alerts sent to Discord |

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

## What CI checks

File: `.github/workflows/ci.yaml`. It runs on every push to `main`, every pull request, and on demand.

| Job | What it does | Same as locally |
|---|---|---|
| **Tests (orders / payments / inventory)** | Installs Python 3.12 and the service's packages, runs pytest | `cd services\orders; pytest` |
| **Helm charts** | `helm lint` + `helm template` for both charts, with each service's values | [helm.md](helm.md) |
| **Alert rules (promtool)** | `promtool check rules` + `promtool test rules` | [alerts.md](alerts.md#test-the-rules-promtool) |
| **Docker build (orders / payments / inventory)** | Builds each image (not pushed anywhere yet) | `docker build services\orders` |

That is 8 jobs in total, all in parallel: a run takes about 1–2 minutes.

Design notes:

- **Least privilege:** `permissions: contents: read`. The workflow can only read the code; it can't change the repository or publish anything.
- **No secrets** are used by CI.
- **Pinned tool versions** (Python 3.12, Helm v4.2.2, Prometheus v3.16.0) match the development PC, so "works on my machine" also means "works in CI".
- **Caching:** pip packages and Docker layers are cached between runs, so later runs are faster.
- **`fail-fast: false`:** if one service's tests fail, the others still finish, so you see every problem at once.
- **`concurrency`:** a new push to the same branch cancels the old, now outdated run.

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
0 cancelled, 0 failing, 8 successful, 0 skipped, and 0 pending checks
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
| Docker build | A Dockerfile mistake or a package that won't install | `docker build services\<service>` |
| Job never starts / "workflow file issue" | Invalid YAML in `ci.yaml` | The Actions tab shows the line number |
| `refusing to allow an OAuth App to create or update workflow` when pushing | Your `gh` login lacks the `workflow` scope | `gh auth refresh -s workflow` |

## Cost

The repository is public, so GitHub Actions minutes are free and unlimited (on GitHub's standard runners).
