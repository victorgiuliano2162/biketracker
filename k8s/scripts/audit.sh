#!/usr/bin/env bash
set -euo pipefail

# Auditoria automática (somente leitura) dos requisitos de Projeto-Kubernetes-texto.pdf.
# Valida cluster (3 servers), vIP único, distribuição 1 réplica por nó com anti-affinity,
# banco PostGIS HA (1 Primary + 2 Standby) e resposta HTTP 200.

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
K8S_DIR="$ROOT_DIR/k8s"
ENV_FILE="$K8S_DIR/cluster.env"
NAMESPACE="biketracker"

APP_VIP="${1:-}"
if [[ -z "$APP_VIP" && -f "$ENV_FILE" ]]; then
  # shellcheck disable=SC1090
  source "$ENV_FILE"
fi
APP_VIP="${APP_VIP:-192.168.1.241}"

PASS=0
FAIL=0

check() {
  local label="$1"
  local ok="$2"
  local detail="$3"
  if [[ "$ok" == "true" ]]; then
    printf "[PASS] %-48s %s\n" "$label" "$detail"
    PASS=$((PASS + 1))
  else
    printf "[FAIL] %-48s %s\n" "$label" "$detail"
    FAIL=$((FAIL + 1))
  fi
}

echo "=================================================================="
echo " Auditoria Kubernetes BikeTracker — Requisitos Projeto-Kubernetes"
echo " vIP alvo: http://${APP_VIP}/"
echo "=================================================================="

# 1. Cluster k3s com 3 servers Ready (control-plane)
READY_SERVERS=$(kubectl get nodes --no-headers 2>/dev/null | awk '$2 == "Ready" && $3 ~ /control-plane/ {c++} END {print c+0}')
check "1. 3 nós k3s server Ready (control-plane)" \
  "$( [[ "$READY_SERVERS" -eq 3 ]] && echo true || echo false )" \
  "(${READY_SERVERS}/3)"

# 2. Traefik como DaemonSet nos 3 nós + External-IP == APP_VIP
TRAEFIK_READY=$(kubectl get daemonset traefik -n kube-system -o jsonpath='{.status.numberReady}' 2>/dev/null || echo 0)
TRAEFIK_IP=$(kubectl get svc traefik -n kube-system -o jsonpath='{.status.loadBalancer.ingress[0].ip}' 2>/dev/null || echo "")
check "2. Traefik DaemonSet em 3 nós" \
  "$( [[ "${TRAEFIK_READY:-0}" -ge 3 ]] && echo true || echo false )" \
  "(${TRAEFIK_READY:-0} pods Ready)"
check "3. vIP único atribuído ao Traefik" \
  "$( [[ "$TRAEFIK_IP" == "$APP_VIP" ]] && echo true || echo false )" \
  "(External-IP: ${TRAEFIK_IP:-nenhum})"

# 3. Operador CloudNativePG em HA (>= 2 réplicas)
CNPG_READY=$(kubectl get deployment cnpg-controller-manager -n cnpg-system -o jsonpath='{.status.readyReplicas}' 2>/dev/null || echo 0)
check "4. Operador CNPG em HA (>= 2 réplicas)" \
  "$( [[ "${CNPG_READY:-0}" -ge 2 ]] && echo true || echo false )" \
  "(${CNPG_READY:-0} réplicas Ready)"

# 4. Distribuição 3 réplicas em 3 nós distintos para cada componente
check_component_dist() {
  local name="$1"
  local selector="$2"
  local pods_ready distinct_nodes
  pods_ready=$(kubectl get pods -n "$NAMESPACE" -l "$selector" --no-headers 2>/dev/null | awk '$2 ~ /^1\/1$/ && $3 == "Running" {c++} END {print c+0}')
  distinct_nodes=$(kubectl get pods -n "$NAMESPACE" -l "$selector" -o jsonpath='{range .items[*]}{.spec.nodeName}{"\n"}{end}' 2>/dev/null | sort -u | grep -c . || true)
  check "5. Componente '$name' (3 pods em 3 nós)" \
    "$( [[ "$pods_ready" -eq 3 && "$distinct_nodes" -eq 3 ]] && echo true || echo false )" \
    "(${pods_ready} Ready, ${distinct_nodes} nós distintos)"
}

check_component_dist "frontend (front)" "app=biketracker-front"
check_component_dist "backend (app)" "app=biketracker-app"
check_component_dist "banco (biketracker-db)" "cnpg.io/cluster=biketracker-db"
check_component_dist "storage (minio)" "app=minio"

# 5. Papéis do banco PostGIS (1 Primary + 2 Replicas)
PRIMARY_COUNT=$(kubectl get pods -n "$NAMESPACE" -l cnpg.io/cluster=biketracker-db,cnpg.io/instanceRole=primary --no-headers 2>/dev/null | wc -l | tr -d ' ')
REPLICA_COUNT=$(kubectl get pods -n "$NAMESPACE" -l cnpg.io/cluster=biketracker-db,cnpg.io/instanceRole=replica --no-headers 2>/dev/null | wc -l | tr -d ' ')
check "6. PostGIS HA (1 Primary + 2 Standbys)" \
  "$( [[ "$PRIMARY_COUNT" -eq 1 && "$REPLICA_COUNT" -eq 2 ]] && echo true || echo false )" \
  "(Primary=${PRIMARY_COUNT}, Standby=${REPLICA_COUNT})"

# 6. Anti-affinity garantida na configuração
FRONT_AA=$(kubectl get deployment front -n "$NAMESPACE" -o jsonpath='{.spec.template.spec.affinity.podAntiAffinity.requiredDuringSchedulingIgnoredDuringExecution[0].topologyKey}' 2>/dev/null || echo "")
APP_AA=$(kubectl get deployment app -n "$NAMESPACE" -o jsonpath='{.spec.template.spec.affinity.podAntiAffinity.requiredDuringSchedulingIgnoredDuringExecution[0].topologyKey}' 2>/dev/null || echo "")
MINIO_AA=$(kubectl get statefulset minio -n "$NAMESPACE" -o jsonpath='{.spec.template.spec.affinity.podAntiAffinity.requiredDuringSchedulingIgnoredDuringExecution[0].topologyKey}' 2>/dev/null || echo "")
DB_AA=$(kubectl get cluster biketracker-db -n "$NAMESPACE" -o jsonpath='{.spec.affinity.podAntiAffinityType}' 2>/dev/null || echo "")
AA_OK="false"
if [[ "$FRONT_AA" == "kubernetes.io/hostname" && "$APP_AA" == "kubernetes.io/hostname" && "$MINIO_AA" == "kubernetes.io/hostname" && "$DB_AA" == "required" ]]; then
  AA_OK="true"
fi
check "7. Anti-affinity 'required' nos 4 componentes" "$AA_OK" "(front/app/minio/db)"

# 7. Teste HTTP 200 no vIP (comando oficial do PDF) e /api/health
HTTP_CODE=$(curl -s -o /dev/null -m 3 -w '%{http_code}' "http://${APP_VIP}/" || echo "000")
check "8. HTTP 200 em http://${APP_VIP}/" \
  "$( [[ "$HTTP_CODE" == "200" ]] && echo true || echo false )" \
  "(HTTP ${HTTP_CODE})"

HEALTH_JSON=$(curl -s -m 3 "http://${APP_VIP}/api/health" || echo "")
HEALTH_OK=$(echo "$HEALTH_JSON" | grep -q '"status":"UP"' && echo true || echo false)
check "9. API Health (/api/health -> UP)" "$HEALTH_OK" "${HEALTH_JSON:-sem resposta}"

echo "=================================================================="
echo " Resultado: ${PASS} PASS | ${FAIL} FAIL"
echo "=================================================================="
[[ "$FAIL" -eq 0 ]]
