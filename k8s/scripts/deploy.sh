#!/usr/bin/env bash
set -euo pipefail

# Deploy idempotente e auditável da stack BikeTracker em cluster k3s de 3 servers.
# Uso:
#   ./k8s/scripts/deploy.sh                 # Implanta/atualiza toda a stack
#   ./k8s/scripts/deploy.sh --seed --audit  # Implanta, popula banco 1x e audita requisitos

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
K8S_DIR="$ROOT_DIR/k8s"
ENV_FILE="$K8S_DIR/cluster.env"
NAMESPACE="biketracker"
RUN_SEED=false
RUN_AUDIT=false
TARGET_NODES=3

while [[ $# -gt 0 ]]; do
  case "$1" in
    --seed)
      RUN_SEED=true
      shift
      ;;
    --audit)
      RUN_AUDIT=true
      shift
      ;;
    --nodes)
      TARGET_NODES="${2:-}"
      if [[ "$TARGET_NODES" != "2" && "$TARGET_NODES" != "3" ]]; then
        echo "ERRO: --nodes aceita apenas 2 ou 3." >&2
        exit 1
      fi
      shift 2
      ;;
    -h|--help)
      echo "Uso: $0 [--nodes <2|3>] [--seed] [--audit]"
      exit 0
      ;;
    *)
      echo "ERRO: argumento desconhecido '$1'." >&2
      exit 1
      ;;
  esac
done

echo "==> [1/9] Verificando pré-requisitos..."
for cmd in kubectl curl python3; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "ERRO: comando '$cmd' não encontrado no PATH." >&2
    exit 1
  fi
done

if [[ ! -f "$ENV_FILE" ]]; then
  echo "ERRO: $ENV_FILE não encontrado. Copie k8s/cluster.env.example para k8s/cluster.env." >&2
  exit 1
fi

if [[ ! -f "$ROOT_DIR/.env" ]]; then
  echo "    Arquivo .env não encontrado — gerando automaticamente via setup-dev.sh..."
  bash "$ROOT_DIR/setup-dev.sh"
fi

# shellcheck disable=SC1090
source "$ENV_FILE"

for var in APP_VIP BACKEND_IMAGE FRONTEND_IMAGE CNPG_VERSION METALLB_VERSION; do
  if [[ -z "${!var:-}" ]]; then
    echo "ERRO: variável obrigatória '$var' não definida em $ENV_FILE." >&2
    exit 1
  fi
done

echo "==> [2/9] Verificando ${TARGET_NODES} nós k3s Ready..."
READY_NODES=$(kubectl get nodes --no-headers | awk '$2 == "Ready" {count++} END {print count+0}')
if [[ "$READY_NODES" -lt "$TARGET_NODES" ]]; then
  echo "ERRO: esperados ${TARGET_NODES} nós Ready, encontrados $READY_NODES." >&2
  kubectl get nodes -o wide >&2
  exit 1
fi
kubectl get nodes -o wide

echo "==> [3/9] Instalando MetalLB (${METALLB_VERSION}) e configurando vIP (${APP_VIP})..."
kubectl apply -f "https://raw.githubusercontent.com/metallb/metallb/${METALLB_VERSION}/config/manifests/metallb-native.yaml"
kubectl rollout status deployment/controller -n metallb-system --timeout=180s
kubectl rollout status daemonset/speaker -n metallb-system --timeout=180s

sed "s|192.168.1.241|${APP_VIP}|g" "$K8S_DIR/01-networking/metallb-pool.yaml" | kubectl apply -f -

echo "==> [4/9] Configurando Traefik como DaemonSet (${TARGET_NODES} nós) com vIP ${APP_VIP}..."
sed "s|192.168.1.241|${APP_VIP}|g" "$K8S_DIR/01-networking/traefik-helmchartconfig.yaml" | kubectl apply -f -
echo "    Aguardando DaemonSet/traefik ficar disponível nos ${TARGET_NODES} nós..."
for i in $(seq 1 60); do
  if kubectl get daemonset traefik -n kube-system >/dev/null 2>&1; then
    DESIRED=$(kubectl get daemonset traefik -n kube-system -o jsonpath='{.status.desiredNumberScheduled}')
    READY=$(kubectl get daemonset traefik -n kube-system -o jsonpath='{.status.numberReady}')
    if [[ -n "$DESIRED" && "$DESIRED" -ge "$TARGET_NODES" && "$READY" == "$DESIRED" ]]; then
      echo "    Traefik DaemonSet pronto ($READY/$DESIRED nós)."
      break
    fi
  fi
  if [[ "$i" -eq 60 ]]; then
    echo "ERRO: timeout aguardando Traefik DaemonSet em kube-system." >&2
    exit 1
  fi
  sleep 3
done

echo "==> [5/9] Instalando operador CloudNativePG (v${CNPG_VERSION}) em modo HA (${TARGET_NODES} réplicas)..."
kubectl apply --server-side -f \
  "https://raw.githubusercontent.com/cloudnative-pg/cloudnative-pg/release-${CNPG_VERSION%.*}/releases/cnpg-${CNPG_VERSION}.yaml"
kubectl scale deployment/cnpg-controller-manager -n cnpg-system --replicas="${TARGET_NODES}"
kubectl rollout status deployment/cnpg-controller-manager -n cnpg-system --timeout=180s

echo "==> [6/9] Criando namespace e Secrets (a partir de .env)..."
kubectl apply -f "$K8S_DIR/02-database/namespace.yaml"

set -a
# shellcheck disable=SC1091
source "$ROOT_DIR/.env"
set +a

MINIO_ACCESS_KEY="${MINIO_ACCESS_KEY:-minioadmin}"
MINIO_SECRET_KEY="${MINIO_SECRET_KEY:-minioadmin123}"
MAIL_USERNAME="${MAIL_USERNAME:-}"
MAIL_PASSWORD="${MAIL_PASSWORD:-}"
POSTGRES_PASSWORD="${POSTGRES_PASSWORD:-postgres}"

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

echo "==> [7/9] Subindo PostGIS HA (${TARGET_NODES} instâncias) e MinIO Distributed HA (${TARGET_NODES} pods x 2 PVCs)..."
if [[ "$TARGET_NODES" -eq 2 ]]; then
  sed "s|instances: 3|instances: 2|g" "$K8S_DIR/02-database/postgres-cluster.yaml" | kubectl apply -f -
  sed -e "s|replicas: 3|replicas: 2|g" -e "s|minio-{0...2}|minio-{0...1}|g" "$K8S_DIR/03-storage/minio-statefulset.yaml" | kubectl apply -f -
else
  kubectl apply -f "$K8S_DIR/02-database/postgres-cluster.yaml"
  kubectl apply -f "$K8S_DIR/03-storage/minio-statefulset.yaml"
fi

kubectl wait --for=condition=Ready cluster/biketracker-db -n "$NAMESPACE" --timeout=300s
PRIMARY_DB_POD=$(kubectl get pods -n "$NAMESPACE" -l cnpg.io/cluster=biketracker-db,cnpg.io/instanceRole=primary -o jsonpath='{.items[0].metadata.name}')
kubectl exec -n "$NAMESPACE" "$PRIMARY_DB_POD" -c postgres -- \
  psql -U postgres -d postgres -c "GRANT ALL ON SCHEMA public TO biketracker; ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO biketracker;" >/dev/null
kubectl rollout status statefulset/minio -n "$NAMESPACE" --timeout=180s

echo "==> [8/9] Subindo Backend (1 -> ${TARGET_NODES} réplicas) e Frontend (${TARGET_NODES} réplicas)..."
sed "s|192.168.1.241|${APP_VIP}|g" "$K8S_DIR/04-app/backend-configmap.yaml" | kubectl apply -f -
sed "s|biketracker-app:latest|${BACKEND_IMAGE}|g" "$K8S_DIR/04-app/backend-deployment.yaml" | kubectl apply -f -
if [[ "$TARGET_NODES" -eq 2 ]]; then
  sed -e "s|biketracker-front:latest|${FRONTEND_IMAGE}|g" -e "s|replicas: 3|replicas: 2|g" "$K8S_DIR/04-app/frontend-deployment.yaml" | kubectl apply -f -
else
  sed "s|biketracker-front:latest|${FRONTEND_IMAGE}|g" "$K8S_DIR/04-app/frontend-deployment.yaml" | kubectl apply -f -
fi

# Evita race condition na criação inicial do schema Hibernate na primeira subida
kubectl scale deployment/app -n "$NAMESPACE" --replicas=1
kubectl rollout status deployment/app -n "$NAMESPACE" --timeout=240s
kubectl scale deployment/app -n "$NAMESPACE" --replicas="${TARGET_NODES}"
kubectl rollout status deployment/app -n "$NAMESPACE" --timeout=240s
kubectl rollout status deployment/front -n "$NAMESPACE" --timeout=180s

echo "==> [9/9] Aplicando IngressRoutes HTTP (Traefik) no vIP ${APP_VIP}..."
kubectl apply -f "$K8S_DIR/01-networking/ingress-routes.yaml"

if [[ "$RUN_SEED" == "true" ]]; then
  echo ""
  echo "==> Aguardando Traefik rotear http://${APP_VIP}/api/health..."
  for i in $(seq 1 30); do
    if curl -sf "http://${APP_VIP}/api/health" >/dev/null 2>&1; then
      break
    fi
    sleep 2
  done
  echo "==> Verificando se o banco precisa ser populado (--seed)..."
  PRIMARY_POD=$(kubectl get pods -n "$NAMESPACE" -l cnpg.io/cluster=biketracker-db,cnpg.io/instanceRole=primary -o jsonpath='{.items[0].metadata.name}')
  EXISTING_USERS=$(kubectl exec -n "$NAMESPACE" "$PRIMARY_POD" -c postgres -- \
    psql -U postgres -d postgres -tAc "SELECT COUNT(*) FROM users WHERE email = 'lucas@biketracker.com';" 2>/dev/null || echo "0")
  if [[ "${EXISTING_USERS// /}" -gt 0 ]]; then
    echo "    Banco já populado (usuário lucas@biketracker.com existente). Ignorando seed."
  else
    python3 "$K8S_DIR/scripts/seed-data.py" --url "http://${APP_VIP}"
  fi
fi

echo ""
echo "=================================================================="
echo " Deploy concluído! Sistema disponível em: http://${APP_VIP}/"
echo " Execute ./k8s/scripts/audit.sh para auditar todos os requisitos."
echo "=================================================================="
kubectl get pods -n "$NAMESPACE" -o wide

if [[ "$RUN_AUDIT" == "true" ]]; then
  echo ""
  bash "$K8S_DIR/scripts/audit.sh" "$APP_VIP"
fi
