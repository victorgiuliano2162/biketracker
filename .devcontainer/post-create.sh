#!/usr/bin/env bash
set -euo pipefail

echo "==> Instalando k3d..."
if ! command -v k3d >/dev/null 2>&1; then
  curl -s https://raw.githubusercontent.com/k3d-io/k3d/main/install.sh | bash
fi

echo "==> Instalando k9s..."
if ! command -v k9s >/dev/null 2>&1; then
  K9S_VERSION="v0.40.10"
  curl -fsSL "https://github.com/derailed/k9s/releases/download/${K9S_VERSION}/k9s_Linux_amd64.tar.gz" -o /tmp/k9s.tar.gz
  tar -xzf /tmp/k9s.tar.gz -C /tmp k9s
  sudo mv /tmp/k9s /usr/local/bin/k9s
  rm -f /tmp/k9s.tar.gz
fi

echo "==> Verificando .env..."
if [ ! -f ".env" ] && [ -f ".env.example" ]; then
  cp .env.example .env
  echo "    .env criado a partir de .env.example."
fi

echo "==> Verificando certificados TLS em nginx/certs/..."
if [ ! -f "nginx/certs/cert.pem" ] || [ ! -f "nginx/certs/key.pem" ]; then
  mkdir -p nginx/certs
  openssl req -x509 -nodes -days 365 -newkey rsa:2048 \
    -keyout nginx/certs/key.pem \
    -out nginx/certs/cert.pem \
    -subj "/CN=localhost/O=BikeTracker/C=BR"
  echo "    Certificados autoassinados gerados em nginx/certs/."
fi

echo "==> Ambiente pronto! Execute ./k8s/scripts/deploy.sh para subir o cluster."
