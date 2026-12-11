#!/usr/bin/env bash
set -euo pipefail

# Script alinhado ao roteiro de apresentação e teste de falha de Projeto-Kubernetes-texto.pdf.
# Modos:
#   ./k8s/scripts/test-failover.sh              # Monitor contínuo oficial (curl 1 req/s no vIP)
#   ./k8s/scripts/test-failover.sh --check-db   # Exibe nós, pods, Primary atual, grava e lê tabela failover_test

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
K8S_DIR="$ROOT_DIR/k8s"
ENV_FILE="$K8S_DIR/cluster.env"
NAMESPACE="biketracker"

MODE="monitor"
VIP_ARG=""

for arg in "$@"; do
  case "$arg" in
    --monitor)
      MODE="monitor"
      ;;
    --check-db)
      MODE="check-db"
      ;;
    -h|--help)
      echo "Uso:"
      echo "  $0 [--monitor] [VIP]   # Executa o monitor curl (1 req/s) em http://<VIP>/"
      echo "  $0 --check-db          # Mostra pods/nós, grava registro de teste e lista dados no Primary"
      exit 0
      ;;
    *)
      VIP_ARG="$arg"
      ;;
  esac
done

APP_VIP="$VIP_ARG"
if [[ -z "$APP_VIP" && -f "$ENV_FILE" ]]; then
  # shellcheck disable=SC1090
  source "$ENV_FILE"
fi
APP_VIP="${APP_VIP:-192.168.1.241}"

if [[ "$MODE" == "monitor" ]]; then
  echo "Monitorando http://${APP_VIP}/ (Ctrl+C para encerrar)..."
  while true; do
    printf '%s ' "$(date +%T)"
    curl -s -o /dev/null -m 2 -w '%{http_code}\n' "http://${APP_VIP}/" || true
    sleep 1
  done
  exit 0
fi

echo "==> 1. Nós do cluster:"
kubectl get nodes -o wide

echo ""
echo "==> 2. Distribuição dos pods no namespace '$NAMESPACE':"
kubectl get pods -n "$NAMESPACE" -o wide

echo ""
echo "==> 3. Instâncias PostGIS (Primary vs Replicas):"
kubectl get pods -n "$NAMESPACE" -l cnpg.io/cluster=biketracker-db -L cnpg.io/instanceRole -o wide

PRIMARY_POD=$(kubectl get pods -n "$NAMESPACE" \
  -l cnpg.io/cluster=biketracker-db,cnpg.io/instanceRole=primary \
  -o jsonpath='{.items[0].metadata.name}')
PRIMARY_NODE=$(kubectl get pod "$PRIMARY_POD" -n "$NAMESPACE" -o jsonpath='{.spec.nodeName}')

echo ""
echo "==> 4. Gravando registro de verificação no Primary atual ($PRIMARY_POD em $PRIMARY_NODE)..."
kubectl exec -n "$NAMESPACE" "$PRIMARY_POD" -c postgres -- \
  psql -U postgres -d postgres -c \
  "CREATE TABLE IF NOT EXISTS failover_test (id serial primary key, note text, created_at timestamptz default now());
   INSERT INTO failover_test (note) VALUES ('registro-em-${PRIMARY_POD}-(${PRIMARY_NODE})');
   SELECT * FROM failover_test ORDER BY id;"
