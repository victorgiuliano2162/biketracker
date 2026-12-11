#!/usr/bin/env bash
set -euo pipefail

# Constrói e publica as imagens Docker do backend e frontend em um registry público,
# para que as 3 VMs do laboratório baixem tudo pronto sem precisar compilar.
#
# Uso:
#   ./k8s/scripts/build-and-push.sh docker.io/SEU_USUARIO
#   ./k8s/scripts/build-and-push.sh ghcr.io/SEU_USUARIO

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENV_FILE="$ROOT_DIR/k8s/cluster.env"

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  echo "Uso: $0 [prefixo-registry]   (ex.: docker.io/meuusuario ou ghcr.io/meuusuario)"
  exit 0
fi

PREFIX="${1:-}"
if [[ -n "$PREFIX" ]]; then
  PREFIX="${PREFIX%/}"
  BACKEND_IMAGE="${PREFIX}/biketracker-app:latest"
  FRONTEND_IMAGE="${PREFIX}/biketracker-front:latest"
elif [[ -f "$ENV_FILE" ]]; then
  # shellcheck disable=SC1090
  source "$ENV_FILE"
else
  echo "ERRO: informe o prefixo do registry (ex.: $0 docker.io/seuusuario)." >&2
  exit 1
fi

for cmd in docker; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "ERRO: comando '$cmd' não encontrado no PATH." >&2
    exit 1
  fi
done

echo "==> [1/4] Buildando backend (${BACKEND_IMAGE})..."
docker build -t "$BACKEND_IMAGE" "$ROOT_DIR/app"

echo "==> [2/4] Buildando frontend (${FRONTEND_IMAGE})..."
docker build -t "$FRONTEND_IMAGE" "$ROOT_DIR/app-front"

echo "==> [3/4] Publicando backend (${BACKEND_IMAGE})..."
docker push "$BACKEND_IMAGE"

echo "==> [4/4] Publicando frontend (${FRONTEND_IMAGE})..."
docker push "$FRONTEND_IMAGE"

echo ""
echo "=================================================================="
echo " Imagens publicadas com sucesso!"
if [[ -n "$PREFIX" ]]; then
  echo " No dia da apresentação, execute na VM 1:"
  echo "   sudo ./k8s/scripts/install-node.sh --role init --images-prefix ${PREFIX}"
fi
echo "=================================================================="
