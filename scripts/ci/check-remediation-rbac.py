#!/usr/bin/env python3
"""CI guard: the permissions around remediation stay exactly as reviewed (docs/remediation.md).

Checks, in the files in Git:
  1. The remediator's Kubernetes Roles (deploy/helm/values/remediator.yaml): reads only, plus
     `patch` on exactly the orders/payments/inventory Deployments. Nothing else may write:
     no create/update/delete, no Secrets, exec, wildcards, escalate, bind or impersonate.
  2. The investigator's Role (deploy/helm/values/investigator.yaml): read-only, no Secrets.
  3. The admission policy (deploy/policies/remediator-restart-only.yaml) exists, fails closed,
     targets the remediator's ServiceAccount and denies (not just warns).
  4. The Argo CD account `remediator` (deploy/argocd/argocd-values.yaml): API key only,
     disabled in Git (enabled only by hand during an approved live test), and ONLY `get` and
     `sync` on incidentlens/orders, payments and inventory; nothing else for anyone new. A sync
     to another Git revision needs `override` (requireOverridePrivilegeForRevisionSync).
  5. No token value is written into any values file's plain `env`.

Run:   python scripts/ci/check-remediation-rbac.py [repo root]
Exit:  0 = all good; 1 = something is wider than reviewed (every problem is printed).
"""

import sys
from pathlib import Path

import yaml

TARGETS = {"orders", "payments", "inventory"}
READ_VERBS = {"get", "list", "watch"}
DANGEROUS_RESOURCES = {"secrets", "*", "pods/exec", "pods/attach", "pods/portforward",
                       "serviceaccounts/token", "roles", "rolebindings", "clusterroles",
                       "clusterrolebindings"}
REMEDIATOR_SA = "system:serviceaccount:incidentlens:remediator"
EXPECTED_ARGO_LINES = {
    *(f"p, role:remediator-sync, applications, {action}, incidentlens/{t}, allow"
      for t in TARGETS for action in ("get", "sync")),
    "g, remediator, role:remediator-sync",
}

problems: list[str] = []


def fail(message: str) -> None:
    problems.append(message)


def check_rule(where: str, rule: dict, *, may_patch_deployments: bool) -> None:
    verbs = set(rule.get("verbs", []))
    resources = set(rule.get("resources", []))
    groups = set(rule.get("apiGroups", []))
    if "nonResourceURLs" in rule:
        fail(f"{where}: nonResourceURLs are not allowed")
    if "*" in groups or "*" in verbs:
        fail(f"{where}: wildcards are not allowed ({rule})")
    if resources & DANGEROUS_RESOURCES:
        fail(f"{where}: forbidden resources {sorted(resources & DANGEROUS_RESOURCES)}")
    writes = verbs - READ_VERBS
    if not writes:
        return
    is_target_deployments = (groups == {"apps"} and resources == {"deployments"}
                             and rule.get("resourceNames") and set(rule["resourceNames"]) <= TARGETS)
    if writes == {"patch"} and may_patch_deployments and is_target_deployments:
        return    # the one reviewed write: restart (narrowed further by the admission policy)
    fail(f"{where}: write verbs {sorted(writes)} are only allowed as `patch` on the "
         f"orders/payments/inventory Deployments ({rule})")


def check_values(root: Path, name: str, *, may_patch_deployments: bool) -> dict:
    values = yaml.safe_load((root / f"deploy/helm/values/{name}.yaml").read_text(encoding="utf-8"))
    rbac = values.get("rbac") or {}
    for i, rule in enumerate(rbac.get("rules") or []):
        check_rule(f"{name} Role rule {i + 1}", rule, may_patch_deployments=may_patch_deployments)
    for namespace, rules in (rbac.get("otherNamespaces") or {}).items():
        for i, rule in enumerate(rules or []):
            # Writes outside the service's own namespace: never.
            check_rule(f"{name} Role in {namespace}, rule {i + 1}", rule, may_patch_deployments=False)
    for key, value in (values.get("env") or {}).items():
        if any(word in key.upper() for word in ("TOKEN", "PASSWORD", "SECRET", "WEBHOOK_URL")):
            fail(f"{name}: {key} must come from a Secret (secretEnv), not a value in Git")
    return values


def check_policy(root: Path) -> None:
    path = root / "deploy/policies/remediator-restart-only.yaml"
    if not path.exists():
        fail(f"{path.relative_to(root)} is missing: the remediator's `patch` needs its admission policy")
        return
    docs = [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]
    policy = next((d for d in docs if d.get("kind") == "ValidatingAdmissionPolicy"), None)
    binding = next((d for d in docs if d.get("kind") == "ValidatingAdmissionPolicyBinding"), None)
    if policy is None or binding is None:
        fail("admission policy: the policy and its binding must both be in the file")
        return
    spec = policy["spec"]
    if spec.get("failurePolicy") != "Fail":
        fail("admission policy: failurePolicy must be Fail (reject when the policy can't be evaluated)")
    conditions = " ".join(c.get("expression", "") for c in spec.get("matchConditions", []))
    if REMEDIATOR_SA not in conditions:
        fail(f"admission policy: must match the ServiceAccount {REMEDIATOR_SA}")
    text = " ".join(v.get("expression", "") for v in spec.get("validations", []))
    for needed in ("oldObject.spec.template.spec", "restartKey", "'orders', 'payments', 'inventory'"):
        if needed not in text:
            fail(f"admission policy: a validation using {needed!r} is missing")
    if binding["spec"].get("policyName") != policy["metadata"]["name"]:
        fail("admission policy: the binding does not point at the policy")
    if binding["spec"].get("validationActions") != ["Deny"]:
        fail("admission policy: the binding's validationActions must be exactly [Deny]")


def check_argocd(root: Path) -> None:
    values = yaml.safe_load((root / "deploy/argocd/argocd-values.yaml").read_text(encoding="utf-8"))
    configs = values.get("configs") or {}
    accounts = {k: v for k, v in (configs.get("cm") or {}).items() if k.startswith("accounts.")}
    if accounts.get("accounts.remediator") != "apiKey":
        fail("Argo CD: accounts.remediator must be exactly `apiKey` (no UI login)")
    if str(accounts.get("accounts.remediator.enabled")).lower() != "false":
        fail('Argo CD: accounts.remediator.enabled must be "false" in Git '
             "(enabled only by hand during an approved live test)")
    cm = configs.get("cm") or {}
    if str(cm.get("application.sync.requireOverridePrivilegeForRevisionSync")).lower() != "true":
        fail('Argo CD: application.sync.requireOverridePrivilegeForRevisionSync must be "true" '
             "(a sync to another Git revision needs the override permission)")
    extra = set(accounts) - {"accounts.remediator", "accounts.remediator.enabled"}
    if extra:
        fail(f"Argo CD: unreviewed accounts {sorted(extra)}")
    rbac = configs.get("rbac") or {}
    if rbac.get("policy.default", "") != "":
        fail("Argo CD: policy.default must stay empty (no permissions unless granted)")
    lines = {" ".join(line.split()).replace(" ,", ",") for line in
             (rbac.get("policy.csv") or "").splitlines() if line.strip() and not line.strip().startswith("#")}
    lines = {", ".join(part.strip() for part in line.split(",")) for line in lines}
    if lines != EXPECTED_ARGO_LINES:
        for line in sorted(lines - EXPECTED_ARGO_LINES):
            fail(f"Argo CD: unreviewed permission line: {line}")
        for line in sorted(EXPECTED_ARGO_LINES - lines):
            fail(f"Argo CD: missing permission line: {line}")


def main() -> int:
    root = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    check_values(root, "remediator", may_patch_deployments=True)
    check_values(root, "investigator", may_patch_deployments=False)
    check_policy(root)
    check_argocd(root)
    for problem in problems:
        print(f"::error::{problem}")
    if problems:
        print(f"FAIL: {len(problems)} problem(s); see docs/remediation.md, 'Permissions'")
        return 1
    print("OK: remediator Roles, investigator Role, admission policy and Argo CD account are as reviewed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
