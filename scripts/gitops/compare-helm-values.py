"""Compare a Helm release's live values with the values file in Git.

Argo CD itself is installed by hand with Helm (docs/gitops.md), so nothing re-applies
deploy/argocd/argocd-values.yaml automatically. This script tells you whether the cluster
still runs exactly what the file says.

Usage (PowerShell):
    helm get values argocd -n argocd --kube-context kind-incidentlens -o json |
        python scripts/gitops/compare-helm-values.py deploy/argocd/argocd-values.yaml

It prints only the PATHS of keys that differ (for example configs.cm."accounts.remediator.enabled"),
never a value, so it is safe even if a value were a secret.

Exit code: 0 identical, 1 different, 2 could not compare (bad input).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml


def flatten(value: object, prefix: str = "") -> dict[str, object]:
    """{"a": {"b": 1}} -> {"a.b": 1}. Keys containing a dot are quoted so paths stay unambiguous."""
    if isinstance(value, dict) and value:
        out: dict[str, object] = {}
        for key, child in value.items():
            part = f'"{key}"' if "." in str(key) else str(key)
            out.update(flatten(child, f"{prefix}.{part}" if prefix else part))
        return out
    return {prefix: value}


def differences(live: dict, wanted: dict) -> list[str]:
    a, b = flatten(live), flatten(wanted)
    lines = []
    for path in sorted(a.keys() | b.keys()):
        if path not in a:
            lines.append(f"only in the file:    {path}")
        elif path not in b:
            lines.append(f"only in the cluster: {path}")
        elif a[path] != b[path]:
            lines.append(f"different value:     {path}")
    return lines


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: helm get values ... -o json | python compare-helm-values.py <values.yaml>")
        return 2
    try:
        live = json.loads(sys.stdin.read() or "{}") or {}
        wanted = yaml.safe_load(Path(sys.argv[1]).read_text(encoding="utf-8")) or {}
    except (OSError, ValueError, yaml.YAMLError) as exc:
        # The exception type only: a parse error message could quote part of the input.
        print(f"could not compare: {type(exc).__name__}")
        return 2
    diff = differences(live, wanted)
    for line in diff:
        print(line)
    return 1 if diff else 0


if __name__ == "__main__":
    sys.exit(main())
