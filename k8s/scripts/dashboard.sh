#!/usr/bin/env bash
set -euo pipefail

echo "=================================================================="
echo " Headlamp Kubernetes Dashboard"
echo " URL: http://localhost:4466"
echo "=================================================================="
echo ""
echo "Token de login (copie e cole na tela do Headlamp):"
echo ""
kubectl create token headlamp-admin -n kube-system --duration=24h
echo ""
echo "=================================================================="
echo "Pressione Ctrl+C para encerrar o port-forward."
kubectl port-forward -n kube-system svc/headlamp 4466:80
