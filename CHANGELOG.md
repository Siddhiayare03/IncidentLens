# Changelog

What changed in each release. Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versions follow [Semantic Versioning](https://semver.org/). At a release, every service and the
Helm chart carry the release's version (CI checks this when a `v*` tag is pushed); between
releases, each service's version moves on its own.

## [1.0.0] - 2026-12-11

The first complete release: detection, incident management, investigation and controlled
remediation, running on a local kind cluster and deployed through GitOps. 759 automated tests.

### Phase 1: application foundation
- Three FastAPI microservices (orders, payments, inventory) with health endpoints, Pydantic
  validation, structured logging, unit tests and non-root Docker images.

### Phase 2: Kubernetes and observability
- kind cluster, a shared Helm chart, readiness and liveness probes.
- Prometheus, Grafana dashboards, Alertmanager rules with promtool tests; Loki and Alloy for
  logs; OpenTelemetry traces into Tempo ([observability.md](docs/observability.md)).

### Phase 3: CI/CD and GitOps
- GitHub Actions: tests, Helm, alert-rule and Alertmanager checks, image builds pushed to GHCR.
- Argo CD (app of apps) deploys every change from Git; `git revert` is a real rollback.
- Discord notifications for alerts ([gitops.md](docs/gitops.md), [ci-cd.md](docs/ci-cd.md)).

### Phase 4: SRE and incident management
- SLIs, SLOs, error budgets and burn-rate alerts ([slo.md](docs/slo.md)).
- incident-manager on PostgreSQL: alerts become incidents (deduplication, correlation by service,
  reopen on flapping, auto-resolve), severity classification, MTTD/MTTA/MTTR.
- Runbooks for every alert, postmortem template and drafts.
- Seven chaos scenarios (the six planned plus an error-rate one) with recorded drills; Locust load tests ([chaos.md](docs/chaos.md)).

### Phase 5: AI investigation engine
- investigator: read-only evidence collection (metrics, logs, traces, Kubernetes, deploys), a
  rule-based LangGraph workflow, structured RCA reports with confidence and evidence references,
  "inconclusive" when evidence is insufficient.
- An AI second opinion behind an evidence guard (offline fake model; a paid model is built in
  but not enabled).
- Automatic investigation of every new incident, summary posted to Discord
  ([investigator.md](docs/investigator.md)).

### Phase 6: evaluation and controlled remediation
- Evaluation on labelled incidents: 6/6 real incidents correct (5/5 held out), 9/10 synthetic
  (1 designed miss), 0 wrong causes; the AI guard caught 105/105 bad answers
  ([evaluation.md](docs/evaluation.md)).
- remediator: an allowlist of two actions (restart, Argo CD sync) on three services, human
  approval with its own token, pre-checks, cooldown and rate limit, recovery verification,
  append-only audit log, emergency stop. Guarded by RBAC by name, an admission policy and a
  disabled-by-default Argo CD account.
- Two approved live tests succeeded (restart recovered in 15.1 s with 0 failed requests; a
  bad-image drill fixed by an approved sync in 5.0 s); back in **dry-run** since
  ([remediation.md](docs/remediation.md)).

### Hardening (C5)
- Image security: digest-pinned base image, weekly Debian security updates, a Trivy gate
  (no CRITICAL, no fixable HIGH).
- Preflight drift checks for the hand-applied admission policy and Argo CD settings.
- NetworkPolicies: ingress default-deny in `incidentlens`, verified with blocked-path tests
  ([network.md](docs/network.md)).
- Security overview and known gaps ([security.md](docs/security.md), [SECURITY.md](SECURITY.md)).
- Rebuild test: the whole platform rebuilt from Git and the docs in about 15 minutes, backup
  restored ([rebuild.md](docs/rebuild.md)).

### Versions
- orders, payments, inventory, incident-manager, investigator, remediator and the
  `incidentlens-service` chart's `appVersion` are all `1.0.0` (chart version 0.9.0).

### Not included (known limitations)
- Runs on a local single-node kind cluster; the AWS deployment was postponed (cost).
- Remediation executes only during approved tests; paid AI is not enabled.
- See [security.md](docs/security.md#known-limitations) for the security gaps.

## [0.5.0] - 2026-12-04

- The first version tag: the three services with CI, images published to GHCR, Kubernetes,
  Helm and observability (Phases 1-3.2).

[1.0.0]: https://github.com/Siddhiayare03/IncidentLens/compare/v0.5.0...v1.0.0
[0.5.0]: https://github.com/Siddhiayare03/IncidentLens/releases/tag/v0.5.0
