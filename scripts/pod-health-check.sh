#!/bin/bash

NAMESPACE="${1:-default}"

echo "Checking pod health in namespace: $NAMESPACE"
echo "----------------------------------------"

kubectl get pods -n "$NAMESPACE" \
  -o custom-columns="NAME:.metadata.name,STATUS:.status.phase,RESTARTS:.status.containerStatuses[*].restartCount"

echo "----------------------------------------"

UNHEALTHY=$(kubectl get pods -n "$NAMESPACE" --no-headers | awk '$3 != "Running" && $3 != "Completed" {print $1}')

if [ -n "$UNHEALTHY" ]; then
    echo "WARNING: Unhealthy pods detected:"
    echo "$UNHEALTHY"
    exit 1
else
    echo "All pods are healthy or completed."
fi
