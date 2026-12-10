#!/usr/bin/env bash
set -euo pipefail

NAMESPACE="biketracker"

echo "==> 1. Estado atual dos pods nos 3 workers:"
kubectl get pods -n "$NAMESPACE" -o wide

PRIMARY_POD=$(kubectl get pods -n "$NAMESPACE" \
  -l cnpg.io/cluster=biketracker-db,role=primary \
  -o jsonpath='{.items[0].metadata.name}')
PRIMARY_NODE=$(kubectl get pod "$PRIMARY_POD" -n "$NAMESPACE" \
  -o jsonpath='{.spec.nodeName}')

echo ""
echo "==> 2. Primary atual do PostGIS: $PRIMARY_POD (no nó $PRIMARY_NODE)"

echo "==> 3. Gravando registro de teste no Primary antes da falha..."
kubectl exec -n "$NAMESPACE" "$PRIMARY_POD" -c postgres -- \
  psql -U postgres -d postgres -c \
  "CREATE TABLE IF NOT EXISTS failover_test (id serial primary key, note text, created_at timestamptz default now());
   INSERT INTO failover_test (note) VALUES ('antes-do-failover-no-$PRIMARY_POD');
   SELECT * FROM failover_test;"

echo ""
echo "==> 4. Simulando queda do Primary ($PRIMARY_POD)..."
kubectl delete pod "$PRIMARY_POD" -n "$NAMESPACE" --grace-period=0 --force

echo "==> 5. Aguardando CloudNativePG promover uma das réplicas Standby para Primary..."
for i in $(seq 1 40); do
  NEW_PRIMARY=$(kubectl get pods -n "$NAMESPACE" \
    -l cnpg.io/cluster=biketracker-db,role=primary \
    -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)
  if [ -n "$NEW_PRIMARY" ] && [ "$NEW_PRIMARY" != "$PRIMARY_POD" ]; then
    NEW_NODE=$(kubectl get pod "$NEW_PRIMARY" -n "$NAMESPACE" -o jsonpath='{.spec.nodeName}')
    echo "    FAILOVER CONCLUÍDO em ~${i}s! Novo Primary: $NEW_PRIMARY (no nó $NEW_NODE)"
    break
  fi
  sleep 1
done

echo ""
echo "==> 6. Verificando persistência e escrita no novo Primary ($NEW_PRIMARY)..."
kubectl exec -n "$NAMESPACE" "$NEW_PRIMARY" -c postgres -- \
  psql -U postgres -d postgres -c \
  "INSERT INTO failover_test (note) VALUES ('depois-do-failover-no-$NEW_PRIMARY');
   SELECT * FROM failover_test;"

echo ""
echo "==> 7. Testando saúde da aplicação via https://localhost..."
curl -sk https://localhost/api/health || curl -skI https://localhost | head -n 5

echo ""
echo "==> 8. Estado final dos pods (antigo Primary recriado automaticamente como Standby):"
kubectl get pods -n "$NAMESPACE" -l cnpg.io/cluster=biketracker-db -L role -o wide
