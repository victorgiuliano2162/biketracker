# BikeTracker — Manifestos Kubernetes (k3d HA)

Ambiente Kubernetes local com **1 control-plane + 3 workers** (via `k3d`), executando **3 réplicas idênticas** da aplicação (1 por worker), **PostGIS HA** (1 Primary + 2 Standby com failover automático via CloudNativePG) e **MinIO Distributed HA** (3 pods × 2 PVCs).

Para a documentação completa de planejamento, arquitetura, lições aprendidas e resultados de failover, consulte [docs/KUBERNETES_HA.md](../docs/KUBERNETES_HA.md).

## Comandos Rápidos

```bash
# Subir cluster + operador + imagens + stack completa em https://localhost
./k8s/scripts/deploy.sh

# Ver distribuição dos 12 pods nos 3 workers
kubectl get pods -n biketracker -o wide

# Ver qual pod PostGIS é o Primary e quais são as Replicas
kubectl get pods -n biketracker -l cnpg.io/cluster=biketracker-db -L role -o wide

# Testar failover automático ao vivo (derruba o Primary e valida promoção + dados)
./k8s/scripts/test-failover.sh

# Abrir interface gráfica Web (Headlamp em http://localhost:4466)
./k8s/scripts/dashboard.sh

# Abrir interface gráfica no terminal em tempo real (k9s no namespace biketracker)
k9s -n biketracker

# Abrir Console Web do MinIO (http://localhost:9001)
kubectl port-forward -n biketracker svc/minio 9001:9001

# Remover o cluster k3d
./k8s/scripts/teardown.sh
```
