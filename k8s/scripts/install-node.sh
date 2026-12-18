#!/usr/bin/env bash
set -euo pipefail

# Instala e configura um nó k3s server (control-plane + etcd + worker) com
# autodetecção de rede/vIPs, hostname único, firewall UFW e kubeconfig automático.
#
# Uso rápido (hotspot do celular / LAN):
#   VM 1: sudo ./k8s/scripts/install-node.sh --role init --images-prefix docker.io/SEU_USUARIO
#   VM 2: (colar o comando exato impresso ao final da VM 1)
#   VM 3: (colar o comando exato impresso ao final da VM 1)

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
K8S_DIR="$ROOT_DIR/k8s"
ENV_FILE="$K8S_DIR/cluster.env"

ROLE=""
NODE_NUM=""
ARG_CP_VIP=""
ARG_APP_VIP=""
ARG_TOKEN=""
ARG_IMAGES_PREFIX=""
ARG_INTERFACE=""

usage() {
  cat <<EOF
Uso: sudo $0 --role <init|join> [opções]

Opções:
  --role <init|join>       Papel do nó (init no Nó 1; join nos Nós 2 e 3)
  --node-num <1|2|3>       Número do nó para definir hostname único k3s-node-<N>
  --cp-vip <IP>            IP virtual do Control Plane (:6443)
  --app-vip <IP>           IP virtual da Aplicação (:80)
  --token <TOKEN>          Token compartilhado do cluster k3s
  --images-prefix <PREFIX> Prefixo do registry (ex.: docker.io/usuario ou ghcr.io/usuario)
  --interface <IFACE>      Interface de rede para o kube-vip (padrão: autodetectada)
  -h, --help               Exibe esta ajuda
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --role)
      ROLE="${2:-}"
      shift 2
      ;;
    --node-num)
      NODE_NUM="${2:-}"
      shift 2
      ;;
    --cp-vip)
      ARG_CP_VIP="${2:-}"
      shift 2
      ;;
    --app-vip)
      ARG_APP_VIP="${2:-}"
      shift 2
      ;;
    --token)
      ARG_TOKEN="${2:-}"
      shift 2
      ;;
    --images-prefix)
      ARG_IMAGES_PREFIX="${2:-}"
      shift 2
      ;;
    --interface)
      ARG_INTERFACE="${2:-}"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "ERRO: argumento desconhecido '$1'." >&2
      usage >&2
      exit 1
      ;;
  esac
done

if [[ "$ROLE" != "init" && "$ROLE" != "join" ]]; then
  echo "ERRO: informe --role init (Nó 1) ou --role join (Nós 2 e 3)." >&2
  usage >&2
  exit 1
fi

if [[ $EUID -ne 0 ]]; then
  echo "ERRO: este script precisa ser executado como root (sudo)." >&2
  exit 1
fi

for cmd in ip ping curl openssl python3 hostnamectl; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "ERRO: comando obrigatório '$cmd' não encontrado no sistema." >&2
    exit 1
  fi
done

# Carrega cluster.env se já existir
if [[ -f "$ENV_FILE" ]]; then
  # shellcheck disable=SC1090
  source "$ENV_FILE"
fi

# Sobrescreve com argumentos da CLI, se informados
CONTROL_PLANE_VIP="${ARG_CP_VIP:-${CONTROL_PLANE_VIP:-}}"
APP_VIP="${ARG_APP_VIP:-${APP_VIP:-}}"
K3S_TOKEN="${ARG_TOKEN:-${K3S_TOKEN:-biketracker2026}}"
VIP_INTERFACE="${ARG_INTERFACE:-${VIP_INTERFACE:-}}"
K3S_VERSION="${K3S_VERSION:-v1.31.4+k3s1}"
CNPG_VERSION="${CNPG_VERSION:-1.25.1}"
METALLB_VERSION="${METALLB_VERSION:-v0.14.9}"

if [[ -n "$ARG_IMAGES_PREFIX" ]]; then
  PREFIX_CLEAN="${ARG_IMAGES_PREFIX%/}"
  BACKEND_IMAGE="${PREFIX_CLEAN}/biketracker-app:latest"
  FRONTEND_IMAGE="${PREFIX_CLEAN}/biketracker-front:latest"
else
  BACKEND_IMAGE="${BACKEND_IMAGE:-ghcr.io/victorgiuliano2162/biketracker-app:latest}"
  FRONTEND_IMAGE="${FRONTEND_IMAGE:-ghcr.io/victorgiuliano2162/biketracker-front:latest}"
fi

# Detecta interface e IP/CIDR da rota padrão
DEFAULT_IFACE="$(ip -o -4 route show to default | awk '{print $5; exit}')"
if [[ -z "$DEFAULT_IFACE" ]]; then
  echo "ERRO: não foi possível detectar rota padrão IPv4. Verifique a conexão de rede." >&2
  exit 1
fi
LOCAL_CIDR="$(ip -o -4 addr show dev "$DEFAULT_IFACE" | awk '{print $4; exit}')"
LOCAL_IP="${LOCAL_CIDR%/*}"
# Mantém VIP_INTERFACE vazio por padrão para que o kube-vip autodetecte a interface em cada nó
# (evita quebrar nós com nomes de interface diferentes, ex.: wlan0 no host vs enp0s3/ens33 na VM).

echo "==> Rede detectada: interface=${DEFAULT_IFACE}, IP=${LOCAL_CIDR}"

# Define número do nó e hostname único
if [[ -z "$NODE_NUM" ]]; then
  if [[ "$ROLE" == "init" ]]; then
    NODE_NUM="1"
  else
    # Tenta inferir se hostname atual já é k3s-node-2 ou k3s-node-3; senão usa 2/3 via sufixo do IP
    CUR_HOST="$(hostname)"
    if [[ "$CUR_HOST" =~ ^k3s-node-([23])$ ]]; then
      NODE_NUM="${BASH_REMATCH[1]}"
    else
      echo "ERRO: informe --node-num 2 (na VM 2) ou --node-num 3 (na VM 3) para garantir hostname único." >&2
      exit 1
    fi
  fi
fi

TARGET_HOSTNAME="k3s-node-${NODE_NUM}"
echo "==> [1/6] Configurando hostname único '${TARGET_HOSTNAME}'..."
hostnamectl set-hostname "$TARGET_HOSTNAME"
if grep -qE '^127\.0\.1\.1[[:space:]]' /etc/hosts; then
  sed -i "s|^127\.0\.1\.1[[:space:]].*|127.0.1.1 ${TARGET_HOSTNAME}|" /etc/hosts
else
  echo "127.0.1.1 ${TARGET_HOSTNAME}" >> /etc/hosts
fi

# No --role init, autodetecta 2 IPs livres na sub-rede e gera token se necessário
if [[ "$ROLE" == "init" ]]; then
  if [[ -z "$CONTROL_PLANE_VIP" || -z "$APP_VIP" ]]; then
    echo "==> Buscando automaticamente 2 IPs livres na sub-rede ${LOCAL_CIDR}..."
    FREE_IPS=$(python3 - "$LOCAL_CIDR" <<'PY'
import ipaddress, subprocess, sys

net = ipaddress.ip_interface(sys.argv[1]).network
local_ip = ipaddress.ip_interface(sys.argv[1]).ip
hosts = list(net.hosts())
# Varre do final da sub-rede para o início (evita faixa baixa de DHCP)
candidates = [str(ip) for ip in reversed(hosts) if ip != local_ip]

free = []
for ip in candidates:
    # Pula o primeiro IP (geralmente gateway do hotspot)
    if ip == str(hosts[0]):
        continue
    res = subprocess.run(
        ["ping", "-c", "1", "-W", "1", ip],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if res.returncode != 0:
        free.append(ip)
        if len(free) == 2:
            break

if len(free) < 2:
    sys.exit(1)
print(free[0], free[1])
PY
) || {
      echo "ERRO: não foi possível encontrar 2 IPs livres automaticamente em ${LOCAL_CIDR}." >&2
      echo "      Informe manualmente com --cp-vip <IP1> --app-vip <IP2>." >&2
      exit 1
    }
    read -r DETECTED_CP_VIP DETECTED_APP_VIP <<< "$FREE_IPS"
    CONTROL_PLANE_VIP="${CONTROL_PLANE_VIP:-$DETECTED_CP_VIP}"
    APP_VIP="${APP_VIP:-$DETECTED_APP_VIP}"
    echo "    vIPs selecionados: CONTROL_PLANE_VIP=${CONTROL_PLANE_VIP} | APP_VIP=${APP_VIP}"
  fi

  if [[ -z "$K3S_TOKEN" || "$K3S_TOKEN" == "troque-por-um-token-seguro-de-32-chars" ]]; then
    K3S_TOKEN="biketracker2026"
  fi
  NODE1_IP="$LOCAL_IP"
else
  if [[ -z "${CONTROL_PLANE_VIP:-}" ]]; then
    echo "ERRO: para --role join informe --cp-vip (ou copie k8s/cluster.env da VM 1)." >&2
    exit 1
  fi
  APP_VIP="${APP_VIP:-192.168.1.241}"
  NODE1_IP="${NODE1_IP:-$CONTROL_PLANE_VIP}"

  echo "==> Verificando conectividade com o Nó 1 em ${CONTROL_PLANE_VIP}:6443..."
  if ! timeout 4 bash -c "</dev/tcp/${CONTROL_PLANE_VIP}/6443" 2>/dev/null; then
    echo "ERRO: não foi possível conectar em ${CONTROL_PLANE_VIP}:6443." >&2
    echo "      Verifique se:" >&2
    echo "      1) O Nó 1 já terminou o install-node.sh --role init;" >&2
    echo "      2) Todas as VMs estão em Modo Bridge na mesma rede do celular." >&2
    exit 1
  fi
  echo "    Conectividade OK!"
fi

# Grava k8s/cluster.env para os próximos scripts (deploy.sh, audit.sh, test-failover.sh)
echo "==> [2/6] Gravando ${ENV_FILE}..."
cat > "$ENV_FILE" <<EOF
CONTROL_PLANE_VIP="${CONTROL_PLANE_VIP}"
APP_VIP="${APP_VIP}"
VIP_INTERFACE="${VIP_INTERFACE}"
NODE1_IP="${NODE1_IP}"
K3S_TOKEN="${K3S_TOKEN}"
K3S_VERSION="${K3S_VERSION}"
BACKEND_IMAGE="${BACKEND_IMAGE}"
FRONTEND_IMAGE="${FRONTEND_IMAGE}"
CNPG_VERSION="${CNPG_VERSION}"
METALLB_VERSION="${METALLB_VERSION}"
EOF
if [[ -n "${SUDO_USER:-}" ]]; then
  chown "${SUDO_USER}:${SUDO_USER}" "$ENV_FILE"
fi

# Abre portas no UFW caso esteja ativo no Ubuntu
echo "==> [3/6] Verificando firewall (UFW)..."
if command -v ufw >/dev/null 2>&1 && ufw status | grep -q "Status: active"; then
  echo "    UFW ativo: liberando portas do k3s, etcd, Flannel e MetalLB..."
  ufw allow 6443/tcp >/dev/null
  ufw allow 2379:2380/tcp >/dev/null
  ufw allow 10250/tcp >/dev/null
  ufw allow 8472/udp >/dev/null
  ufw allow 7946/tcp >/dev/null
  ufw allow 7946/udp >/dev/null
  ufw allow 80/tcp >/dev/null
  ufw allow 443/tcp >/dev/null
else
  echo "    UFW inativo ou não instalado."
fi

echo "==> [4/6] Preparando /etc/rancher/k3s/config.yaml (role: $ROLE)..."
mkdir -p /etc/rancher/k3s

if [[ "$ROLE" == "init" ]]; then
  cat > /etc/rancher/k3s/config.yaml <<EOF
cluster-init: true
token: "${K3S_TOKEN}"
tls-san:
  - "${CONTROL_PLANE_VIP}"
disable:
  - "servicelb"
write-kubeconfig-mode: "0644"
kube-controller-manager-arg:
  - "node-monitor-period=2s"
  - "node-monitor-grace-period=12s"
kubelet-arg:
  - "node-status-update-frequency=4s"
EOF

  mkdir -p /var/lib/rancher/k3s/server/manifests
  cp "$K8S_DIR/00-cluster/kube-vip-rbac.yaml" /var/lib/rancher/k3s/server/manifests/kube-vip-rbac.yaml
  sed \
    -e "s|value: \"\"|value: \"${VIP_INTERFACE}\"|g" \
    -e "s|value: \"192.168.1.240\"|value: \"${CONTROL_PLANE_VIP}\"|g" \
    "$K8S_DIR/00-cluster/kube-vip-daemonset.yaml" \
    > /var/lib/rancher/k3s/server/manifests/kube-vip-daemonset.yaml
else
  cat > /etc/rancher/k3s/config.yaml <<EOF
server: "https://${CONTROL_PLANE_VIP}:6443"
token: "${K3S_TOKEN}"
tls-san:
  - "${CONTROL_PLANE_VIP}"
disable:
  - "servicelb"
write-kubeconfig-mode: "0644"
kube-controller-manager-arg:
  - "node-monitor-period=2s"
  - "node-monitor-grace-period=12s"
kubelet-arg:
  - "node-status-update-frequency=4s"
EOF
fi

echo "==> [5/6] Instalando k3s server (${K3S_VERSION})..."
CACHE_DIR="$K8S_DIR/.cache"
if [[ -f "$CACHE_DIR/install.sh" && -f "$CACHE_DIR/k3s" && -f "$CACHE_DIR/k3s-airgap-images-amd64.tar.zst" ]]; then
  echo "    Usando cache offline em ${CACHE_DIR}..."
  install -m 755 "$CACHE_DIR/k3s" /usr/local/bin/k3s
  mkdir -p /var/lib/rancher/k3s/agent/images
  cp -f "$CACHE_DIR"/*.tar* /var/lib/rancher/k3s/agent/images/
  INSTALL_K3S_SKIP_DOWNLOAD=true INSTALL_K3S_VERSION="${K3S_VERSION}" bash "$CACHE_DIR/install.sh" server
else
  curl -sfL https://get.k3s.io | INSTALL_K3S_VERSION="${K3S_VERSION}" sh -s - server
fi

echo "==> [6/6] Configurando kubectl automaticamente..."
TARGET_USER="${SUDO_USER:-root}"
TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
mkdir -p "${TARGET_HOME}/.kube"
cp /etc/rancher/k3s/k3s.yaml "${TARGET_HOME}/.kube/config"
sed -i "s|127.0.0.1|${CONTROL_PLANE_VIP}|g" "${TARGET_HOME}/.kube/config"
chown -R "${TARGET_USER}:${TARGET_USER}" "${TARGET_HOME}/.kube"
chmod 600 "${TARGET_HOME}/.kube/config"

if [[ "$ROLE" == "init" ]]; then
  echo "    Aguardando kube-vip responder em ${CONTROL_PLANE_VIP}:6443..."
  for i in $(seq 1 45); do
    if timeout 2 bash -c "</dev/tcp/${CONTROL_PLANE_VIP}/6443" 2>/dev/null; then
      echo "    Control Plane vIP ${CONTROL_PLANE_VIP}:6443 ativo!"
      break
    fi
    sleep 2
  done
fi

k3s kubectl get nodes -o wide

if [[ "$ROLE" == "init" ]]; then
  echo ""
  echo "=================================================================="
  echo " NÓ 1 PRONTO! Execute os comandos abaixo nas outras VMs:"
  echo "=================================================================="
  echo ""
  echo "# Na VM 2:"
  echo "sudo ./k8s/scripts/install-node.sh --role join --node-num 2 --cp-vip ${CONTROL_PLANE_VIP} --app-vip ${APP_VIP}"
  echo ""
  echo "# Na VM 3:"
  echo "sudo ./k8s/scripts/install-node.sh --role join --node-num 3 --cp-vip ${CONTROL_PLANE_VIP} --app-vip ${APP_VIP}"
  echo ""
  echo "# Depois que os 3 nós estiverem Ready, rode na VM 1:"
  echo "./k8s/scripts/deploy.sh --seed --audit"
  echo "=================================================================="
fi
