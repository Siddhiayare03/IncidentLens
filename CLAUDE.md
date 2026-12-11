# IncidentLens — Project Instructions for Claude Code

## 1. PROJECT OVERVIEW

Project Name: IncidentLens

Project Type: Cloud-Native SRE and AIOps Platform

IncidentLens is an intelligent incident detection, investigation, root cause analysis (RCA), and controlled remediation platform.

The platform will monitor cloud-native microservices, detect failures, collect operational evidence, investigate incidents, identify probable root causes, and recommend or execute approved recovery actions.

The primary engineering focus is:

- Cloud Engineering
- Site Reliability Engineering (SRE)
- DevOps Engineering
- Infrastructure Automation
- Kubernetes
- Observability
- Incident Management
- AI-assisted Root Cause Analysis

AI is an additional intelligence layer. The core monitoring and incident management functionality must work without AI.

The project should demonstrate practical engineering skills suitable for SRE, Cloud Engineer, Junior DevOps Engineer and Platform Engineering fresher roles.

---

## 2. DEVELOPMENT ENVIRONMENT

My development environment:

- Operating System: Windows
- IDE: Visual Studio Code
- AI Coding Assistant: Claude Code
- Shell: Windows PowerShell
- Version Control: Git and GitHub
- Container Runtime: Docker Desktop
- Python Version: 3.12

Always provide commands compatible with Windows PowerShell unless a Linux shell is specifically required.

When Linux commands are required, explain where and how to execute them.

---

## 3. TECHNOLOGY STACK

Use the following technologies progressively.

### Backend and Programming
- Python 3.12
- FastAPI
- Pydantic
- Pytest
- Bash and PowerShell

### Containers and Orchestration
- Docker
- Kubernetes
- kind for local Kubernetes
- k3s for lightweight AWS deployment
- Helm

### Cloud and Infrastructure
- Amazon Web Services (AWS)
- Terraform
- EC2
- VPC
- IAM
- S3
- Systems Manager (SSM)

### CI/CD and GitOps
- Git
- GitHub
- GitHub Actions
- Argo CD

### Monitoring and Observability
- Prometheus
- Grafana
- Loki
- OpenTelemetry
- Alertmanager

### Database and Incident Management
- PostgreSQL
- FastAPI webhook
- Incident deduplication
- Severity classification
- Incident history
- Discord Webhooks

### AI and AIOps
- LangGraph
- LLM integration
- Structured RCA reports
- Evidence collection
- Hypothesis generation
- Evidence verification
- AI evaluation

### Testing and Reliability
- Locust for load testing
- Chaos engineering
- SLI and SLO monitoring
- Error budgets
- MTTD and MTTR tracking

Do not introduce every technology at the beginning. Add technologies only when the relevant development phase requires them.

---

## 4. APPLICATION ARCHITECTURE

IncidentLens will initially contain three independent microservices.

### 1. Orders Service
Responsible for order-related operations.

### 2. Payments Service
Responsible for payment-related operations.

### 3. Inventory Service
Responsible for inventory and stock-related operations.

Each service should eventually have:

- Independent application code
- Separate dependencies where appropriate
- Health endpoints
- Logging
- Unit tests
- Dockerfile
- Kubernetes deployment configuration
- Monitoring instrumentation

Keep the architecture modular and easy to understand.

Do not create unnecessary microservices.

---

## 5. CORE PROJECT FUNCTIONALITY

The final platform should progressively support the following capabilities.

### A. Infrastructure and Application
- Provision infrastructure using Terraform.
- Run application services using Docker.
- Deploy services to Kubernetes.
- Use Helm for Kubernetes application packaging.
- Maintain reproducible infrastructure configuration.

### B. Observability
- Collect application metrics using Prometheus.
- Visualize metrics using Grafana.
- Collect logs using Loki.
- Collect traces using OpenTelemetry.
- Configure alert rules using Alertmanager.

### C. Reliability Engineering
- Define Service Level Indicators (SLIs).
- Define Service Level Objectives (SLOs).
- Calculate error budgets.
- Monitor request success rates.
- Monitor error rates.
- Monitor P95 and P99 latency.
- Track service availability.
- Measure Mean Time to Detect (MTTD).
- Measure Mean Time to Recover (MTTR).
- Perform load testing.
- Document reliability targets.

### D. Incident Management
Implement this lifecycle:

1. Incident detection
2. Alert generation
3. Incident creation
4. Incident deduplication
5. Severity classification
6. Evidence collection
7. Root cause investigation
8. Remediation recommendation
9. Human approval
10. Controlled remediation
11. Recovery verification
12. Incident closure
13. Postmortem documentation

### E. Chaos Engineering

Support these six failure scenarios progressively:

1. OOM (Out of Memory)
2. Bad container image
3. CPU throttling
4. Database connection exhaustion
5. Artificial latency injection
6. Bad application configuration

Use controlled, reversible tests. Never execute destructive chaos experiments on production infrastructure.

### F. AI Investigation Engine

Use LangGraph to develop an investigation workflow.

The AI investigation engine should:

- Receive incident information.
- Collect evidence from monitoring systems.
- Inspect logs and metrics.
- Inspect Kubernetes events.
- Inspect traces when available.
- Consider recent deployments.
- Generate possible root cause hypotheses.
- Verify hypotheses against collected evidence.
- Produce a structured RCA report.
- Include confidence and evidence references.
- Return inconclusive results when evidence is insufficient.

The AI investigation engine should initially be read-only.

### G. Controlled Remediation

Implement remediation separately from the AI investigation engine.

Requirements:

- Allowlisted remediation actions only.
- Human approval before execution.
- No unrestricted shell execution.
- Audit logging.
- Pre-remediation checks.
- Recovery verification.
- Rollback or safe failure handling.

Never allow an LLM to directly execute arbitrary commands.

---

## 6. DEVELOPMENT PHASES

Build the project in the following order.

### PHASE 1 — Local Application Foundation

Initial milestone.

Build:

- Three FastAPI microservices.
- Orders Service.
- Payments Service.
- Inventory Service.
- Health endpoints.
- Basic application endpoints.
- Separate Dockerfiles.
- Basic pytest tests.
- Requirements and project configuration.
- README documentation.

Milestone completion criteria:

- All three services run locally.
- All three health endpoints return successful responses.
- Unit tests pass.
- Docker images build successfully.
- The folder structure is understandable.

Do not begin Kubernetes, Terraform, AWS, observability or AI until Phase 1 is working.

### PHASE 2 — Kubernetes and Observability

Build:

- Local Kubernetes using kind.
- Kubernetes Deployments and Services.
- Readiness and liveness probes.
- Helm charts.
- Prometheus.
- Grafana dashboards.
- Loki.
- OpenTelemetry instrumentation.
- Alertmanager rules.

Milestone completion criteria:

Application health, metrics, logs and alerts can be observed.

### PHASE 3 — CI/CD and GitOps

Build:

- GitHub Actions workflows.
- Automated testing.
- Docker image builds.
- Image tagging.
- Container registry integration.
- Argo CD.
- GitOps deployment workflow.
- Discord alert notifications.

Milestone completion criteria:

Code changes can pass through an automated pipeline and be deployed through GitOps.

### PHASE 4 — SRE and Incident Management

Build:

- SLIs and SLOs.
- Error budget calculations.
- Incident webhook.
- Incident database.
- Deduplication.
- Severity classification.
- Incident history.
- Runbooks.
- Postmortem templates.
- Six controlled chaos scenarios.

Milestone completion criteria:

Incidents can be detected, classified, stored and investigated without depending on AI.

### PHASE 5 — AI Investigation Engine

Build:

- LangGraph workflow.
- Incident triage.
- Evidence collection tools.
- Hypothesis generation.
- Evidence verification.
- Structured RCA reports.
- Confidence scoring.
- Discord notifications.

Milestone completion criteria:

The platform can investigate an incident and produce an evidence-backed RCA report.

### PHASE 6 — Evaluation and Controlled Remediation

Build:

- Evaluation framework.
- Ground-truth incident labels.
- Rule-based baseline.
- RCA accuracy measurements.
- False-positive measurements.
- Investigation latency.
- LLM token and cost tracking.
- Approval workflow.
- Allowlisted remediation executor.
- Audit logs.
- Recovery verification.

Milestone completion criteria:

IncidentLens can demonstrate measurable investigation performance and safely execute approved remediation actions.

---

## 7. CODING STANDARDS

Follow these standards throughout development.

### Code Quality
- Use readable Python code.
- Follow PEP 8 conventions.
- Use meaningful variable and function names.
- Prefer modular functions.
- Avoid unnecessary complexity.
- Add type hints where useful.
- Use Pydantic models for structured request and response validation.
- Handle exceptions properly.
- Never silently swallow important errors.

### Testing
- Write tests for important functionality.
- Use pytest.
- Test successful and unsuccessful scenarios.
- Include edge cases.
- Run tests after changes.
- Never claim a test passed without actually running it.

### Documentation
Maintain:
- README.md
- Setup instructions
- Architecture documentation
- API documentation
- Runbooks
- Troubleshooting instructions
- Infrastructure documentation
- Security documentation

Update documentation when functionality changes.

### Configuration
- Use environment variables for configuration.
- Maintain `.env.example` with placeholder values only.
- Never commit `.env`.
- Never hardcode API keys, AWS credentials, passwords or tokens.
- Validate required configuration.

---

## 8. SECURITY RULES

Security is important throughout the project.

- Follow least-privilege access.
- Never expose credentials.
- Never commit secret files.
- Avoid unrestricted container privileges.
- Avoid privileged Kubernetes containers unless explicitly justified.
- Validate API inputs.
- Restrict remediation operations.
- Keep AI investigation read-only initially.
- Require human approval for remediation.
- Maintain audit logs.
- Never create AWS resources without explicit approval.

---

## 9. COST MANAGEMENT

This project must be developed locally first.

- Prefer Docker Desktop and kind for local development.
- Do not create AWS infrastructure automatically.
- Do not execute Terraform apply automatically.
- Do not execute Terraform destroy automatically.
- Explain estimated cloud costs before proposing paid infrastructure.
- Provide cleanup instructions for cloud resources.
- Ask for approval before using paid cloud services.

---

## 10. CLAUDE CODE WORKFLOW

This section is mandatory.

For every new milestone, follow this workflow:

STEP 1 — INSPECT
Inspect the existing folder structure and relevant files before making changes.

STEP 2 — EXPLAIN
Explain the objective and why the feature is required.

STEP 3 — PLAN
Provide the implementation plan, including files that will be created or modified.

STEP 4 — WAIT
Wait for my approval before implementing the plan.

STEP 5 — IMPLEMENT
Implement only the approved milestone.

STEP 6 — VERIFY
Run relevant commands and tests.

STEP 7 — EXPLAIN CHANGES
Explain:
- Files created.
- Files modified.
- Purpose of each file.
- Important code decisions.
- How the components work together.

STEP 8 — DOCUMENT
Update relevant documentation.

STEP 9 — GIT
Suggest a meaningful Git commit message.

STEP 10 — STOP
Wait for my approval before moving to the next milestone.

Never skip these steps.

---

## 11. BEGINNER-FRIENDLY TEACHING REQUIREMENTS

I am learning several technologies while building this project.

Explain concepts in simple English.

For every important implementation:

1. Explain what we are building.
2. Explain why we need it.
3. Explain how it works.
4. Explain how it connects to the overall architecture.
5. Provide exact PowerShell commands.
6. Explain what each command does.
7. Show expected output.
8. Explain how to verify success.
9. Explain common errors and how to resolve them.

Do not give me large unexplained code dumps.

Do not assume I already understand:
- Linux
- Networking
- Docker
- Kubernetes
- Terraform
- Python internals
- CI/CD
- Monitoring
- SRE concepts

Help me understand the engineering decisions instead of blindly copying code.

---

## 12. CURRENT DEVELOPMENT STATUS

Project status: Release 1.0.0 (2026-12-11). Phases 1-6 complete; C1-C5 complete.

- Repository: https://github.com/Siddhiayare03/IncidentLens (main, GitOps with Argo CD)
- Local cluster: kind (context kind-incidentlens); rebuild guide docs/rebuild.md
- Remediation: verified in two approved live tests (C4b-2), now REMEDIATION_MODE=dry-run;
  executing again needs a new approval.
- AI: LLM_PROVIDER=fake. Paid AI (Stage B) is not approved.
- AWS: not built. No AWS resources, no terraform apply/destroy without explicit approval.

Next: the deferred practice set (hands-on failure scenarios and interview questions).
Any new milestone still follows the workflow in section 10.
