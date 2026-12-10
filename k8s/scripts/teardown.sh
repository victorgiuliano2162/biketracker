#!/usr/bin/env bash
set -euo pipefail

CLUSTER_NAME="biketracker"

echo "==> Removendo cluster k3d '$CLUSTER_NAME'..."
k3d cluster delete "$CLUSTER_NAME"
echo "==> Cluster removido com sucesso."
