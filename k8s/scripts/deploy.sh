#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
K8S_DIR="$ROOT_DIR/k8s"
CLUSTER_NAME="biketracker"
NAMESPACE="biketracker"
CNPG_VERSION="1.25.1"

echo "==> [1/8] Verificando pré-requisitos..."
for cmd in docker kubectl k3d; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "ERRO: comando '$cmd' não encontrado no PATH." >&2
    exit 1
  fi
done

if [ ! -f "$ROOT_DIR/.env" ]; then
  echo "ERRO: arquivo .env não encontrado em $ROOT_DIR/.env" >&2
  exit 1
fi

if [ ! -f "$ROOT_DIR/nginx/certs/cert.pem" ] || [ ! -f "$ROOT_DIR/nginx/certs/key.pem" ]; then
  echo "ERRO: certificados TLS não encontrados em $ROOT_DIR/nginx/certs/" >&2
  exit 1
fi

echo "==> [2/8] Criando cluster k3d '$CLUSTER_NAME' (1 server + 3 workers)..."
if k3d cluster list -o json | grep -q "\"name\":\"$CLUSTER_NAME\""; then
  echo "    Cluster '$CLUSTER_NAME' já existe. Reutilizando..."
  k3d kubeconfig merge "$CLUSTER_NAME" --kubeconfig-switch-context >/dev/null
else
  k3d cluster create --config "$K8S_DIR/k3d-config.yaml"
fi

echo "==> Aguardando todos os nós ficarem Ready..."
kubectl wait --for=condition=Ready nodes --all --timeout=120s
kubectl get nodes -o wide

echo "==> [3/8] Instalando operador CloudNativePG (v$CNPG_VERSION)..."
kubectl apply --server-side -f \
  "https://raw.githubusercontent.com/cloudnative-pg/cloudnative-pg/release-${CNPG_VERSION%.*}/releases/cnpg-${CNPG_VERSION}.yaml"

echo "==> Aguardando operador CloudNativePG ficar pronto..."
kubectl rollout status deployment/cnpg-controller-manager -n cnpg-system --timeout=180s

echo "==> [4/8] Buildando e importando imagens locais (backend e frontend)..."
docker build -t biketracker-app:local "$ROOT_DIR/app"
docker build -t biketracker-front:local "$ROOT_DIR/app-front"
k3d image import biketracker-app:local biketracker-front:local -c "$CLUSTER_NAME"

echo "==> [5/8] Criando namespace e Secrets (a partir de .env e nginx/certs)..."
kubectl apply -f "$K8S_DIR/namespace.yaml"

# Carrega .env preservando valores sem aspas extras
set -a
# shellcheck disable=SC1091
source "$ROOT_DIR/.env"
set +a

MINIO_ACCESS_KEY="${MINIO_ACCESS_KEY:-minioadmin}"
MINIO_SECRET_KEY="${MINIO_SECRET_KEY:-minioadmin123}"
MAIL_USERNAME="${MAIL_USERNAME:-}"
MAIL_PASSWORD="${MAIL_PASSWORD:-}"
POSTGRES_PASSWORD="${POSTGRES_PASSWORD:-postgres}"

# Expande \n literais nas chaves PEM (comportamento compatível com docker-compose)
JWT_PRIVATE_KEY_PARSED="$(printf '%b' "${JWT_PRIVATE_KEY}")"
JWT_PUBLIC_KEY_PARSED="$(printf '%b' "${JWT_PUBLIC_KEY}")"

kubectl create secret generic biketracker-secrets \
  -n "$NAMESPACE" \
  --from-literal=JWT_PRIVATE_KEY="${JWT_PRIVATE_KEY_PARSED}" \
  --from-literal=JWT_PUBLIC_KEY="${JWT_PUBLIC_KEY_PARSED}" \
  --from-literal=MAIL_USERNAME="${MAIL_USERNAME}" \
  --from-literal=MAIL_PASSWORD="${MAIL_PASSWORD}" \
  --from-literal=MINIO_ACCESS_KEY="${MINIO_ACCESS_KEY}" \
  --from-literal=MINIO_SECRET_KEY="${MINIO_SECRET_KEY}" \
  --dry-run=client -o yaml | kubectl apply -f -

kubectl create secret generic biketracker-db-auth \
  -n "$NAMESPACE" \
  --type=kubernetes.io/basic-auth \
  --from-literal=username=biketracker \
  --from-literal=password="${POSTGRES_PASSWORD}" \
  --dry-run=client -o yaml | kubectl apply -f -

kubectl create secret tls biketracker-tls \
  -n "$NAMESPACE" \
  --cert="$ROOT_DIR/nginx/certs/cert.pem" \
  --key="$ROOT_DIR/nginx/certs/key.pem" \
  --dry-run=client -o yaml | kubectl apply -f -

echo "==> [6/8] Subindo PostGIS HA (1 Primary + 2 Standby) e MinIO Distributed HA (3 pods x 2 PVCs)..."
kubectl apply -f "$K8S_DIR/postgres/cluster.yaml"
kubectl apply -f "$K8S_DIR/minio/statefulset.yaml"

echo "==> Aguardando cluster PostGIS ficar saudável (3 instâncias)..."
kubectl wait --for=condition=Ready cluster/biketracker-db -n "$NAMESPACE" --timeout=300s

echo "==> Aguardando MinIO Distributed ficar pronto (3 pods)..."
kubectl rollout status statefulset/minio -n "$NAMESPACE" --timeout=180s

echo "==> [7/8] Subindo Backend (1 -> 3 réplicas para evitar race no ddl-auto=update) e Frontend (3 réplicas)..."
kubectl apply -f "$K8S_DIR/backend/configmap.yaml"
kubectl apply -f "$K8S_DIR/backend/deployment.yaml"
kubectl apply -f "$K8S_DIR/frontend/deployment.yaml"

# Evita concorrência na criação inicial do schema Hibernate na primeira subida
kubectl scale deployment/app -n "$NAMESPACE" --replicas=1
kubectl rollout status deployment/app -n "$NAMESPACE" --timeout=240s
kubectl scale deployment/app -n "$NAMESPACE" --replicas=3
kubectl rollout status deployment/app -n "$NAMESPACE" --timeout=240s
kubectl rollout status deployment/front -n "$NAMESPACE" --timeout=120s

echo "==> [8/8] Aplicando Ingress HTTPS (Traefik) e Dashboard Headlamp..."
kubectl apply -f "$K8S_DIR/ingress/traefik.yaml"
kubectl apply -f "$K8S_DIR/dashboard/headlamp.yaml"

echo ""
echo "=================================================================="
echo " Deploy concluído! Acesse: https://localhost"
echo "=================================================================="
kubectl get pods -n "$NAMESPACE" -o wide
