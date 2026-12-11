# BikeTracker em Kubernetes (k3s HA — 3 Servers)

> **Quer só os comandos prontos para copiar e colar?** Acesse [GUIA_RAPIDO.md](GUIA_RAPIDO.md).

Implantação do sistema web **BikeTracker** em cluster Kubernetes **k3s** com **3 máquinas `k3s server`** (cada uma atuando como `control-plane`, `etcd` e `worker`), **vIP único** de acesso com failover automático em **<= 60 s**, **3 réplicas por componente** (1 por nó) e **PostGIS replicado** (1 Primary + 2 Standbys).

---

## 1. Matriz de Atendimento aos Requisitos

| Requisito ([Projeto-Kubernetes-texto.pdf](../Projeto-Kubernetes-texto.pdf)) | Peso | Como foi atendido | Manifestos / Arquivos | Auditoria |
|---|---:|---|---|---|
| **Cluster k3s com 3 servers** (`control-plane` + `etcd` + `worker`) | 15% | Nó 1 inicia com `--cluster-init` (etcd embarcado) e Nós 2 e 3 entram como `k3s server` via `CONTROL_PLANE_VIP`. | [00-cluster/k3s-server-init.yaml.example](00-cluster/k3s-server-init.yaml.example), [00-cluster/k3s-server-join.yaml.example](00-cluster/k3s-server-join.yaml.example), [scripts/install-node.sh](scripts/install-node.sh) | `kubectl get nodes -o wide` |
| **3 réplicas por componente, 1 por nó (garantido na config)** | 20% | `front` (Deployment), `app` (Deployment), `biketracker-db` (CNPG Cluster) e `minio` (StatefulSet) com `replicas/instances: 3` e `podAntiAffinity` `requiredDuringSchedulingIgnoredDuringExecution` por `kubernetes.io/hostname`. Traefik roda como `DaemonSet` nos 3 nós. | [04-app/frontend-deployment.yaml](04-app/frontend-deployment.yaml), [04-app/backend-deployment.yaml](04-app/backend-deployment.yaml), [02-database/postgres-cluster.yaml](02-database/postgres-cluster.yaml), [03-storage/minio-statefulset.yaml](03-storage/minio-statefulset.yaml), [01-networking/traefik-helmchartconfig.yaml](01-networking/traefik-helmchartconfig.yaml) | `kubectl get pods -n biketracker -o wide` |
| **Banco replicado e consistente após falha + escrita com 1 nó fora** | 25% | **CloudNativePG (CNPG)** em HA (`cnpg-controller-manager` com 3 réplicas) gerenciando 1 Primary + 2 Standbys PostGIS 16-3.4 com streaming replication, `failoverDelay: 0` e Service `biketracker-db-rw` apontando sempre para o Primary atual. MinIO usa Distributed `EC:2` (6 drives em 3 nós). | [02-database/postgres-cluster.yaml](02-database/postgres-cluster.yaml), [03-storage/minio-statefulset.yaml](03-storage/minio-statefulset.yaml) | `kubectl get pods -n biketracker -l cnpg.io/cluster=biketracker-db -L cnpg.io/instanceRole -o wide` |
| **vIP único sobrevivendo à queda de qualquer máquina em <= 60 s** | 25% | **kube-vip** (ARP/L2) garante o vIP do Control Plane (`:6443`); **MetalLB** (L2) garante o vIP único da aplicação (`APP_VIP` na porta `:80`); **Traefik DaemonSet** atende HTTP `:80` sem filtro de hostname e com middleware `ha-retry`. Tuning de `node-monitor-grace-period=12s` acelera detecção de queda. | [00-cluster/kube-vip-daemonset.yaml](00-cluster/kube-vip-daemonset.yaml), [01-networking/metallb-pool.yaml](01-networking/metallb-pool.yaml), [01-networking/ingress-routes.yaml](01-networking/ingress-routes.yaml) | `./k8s/scripts/audit.sh` e `./k8s/scripts/test-failover.sh` |
| **Documentação e manifestos reprodutíveis** | 15% | Estrutura numerada por camada (`00-cluster` a `04-app`), configuração centralizada em `cluster.env`, scripts idempotentes e auditoria automatizada. | [README.md](README.md), [cluster.env.example](cluster.env.example), [scripts/deploy.sh](scripts/deploy.sh), [scripts/audit.sh](scripts/audit.sh) | `./k8s/scripts/audit.sh` |

---

## 2. Arquitetura do Cluster

```mermaid
flowchart TB
    Client["Cliente / Monitor curl<br/>http://&lt;APP_VIP&gt;/"] --> MetalLB["MetalLB L2 vIP (&lt;APP_VIP&gt;:80)"]
    Admin["kubectl<br/>https://&lt;CONTROL_PLANE_VIP&gt;:6443"] --> KubeVIP["kube-vip L2 (&lt;CONTROL_PLANE_VIP&gt;:6443)"]

    MetalLB --> Traefik["Traefik IngressRoute (DaemonSet nos 3 nós)"]

    subgraph N1["Máquina 1 — k3s server (control-plane + etcd + worker)"]
        T1["traefik"]
        F1["front"]
        A1["app"]
        DB1["biketracker-db-1 (Primary/Standby)"]
        M1["minio-0 (2 PVCs)"]
    end

    subgraph N2["Máquina 2 — k3s server (control-plane + etcd + worker)"]
        T2["traefik"]
        F2["front"]
        A2["app"]
        DB2["biketracker-db-2 (Primary/Standby)"]
        M2["minio-1 (2 PVCs)"]
    end

    subgraph N3["Máquina 3 — k3s server (control-plane + etcd + worker)"]
        T3["traefik"]
        F3["front"]
        A3["app"]
        DB3["biketracker-db-3 (Primary/Standby)"]
        M3["minio-2 (2 PVCs)"]
    end

    Traefik --> F1 & F2 & F3
    Traefik --> A1 & A2 & A3
    Traefik --> M1 & M2 & M3

    A1 & A2 & A3 -->|"JDBC: biketracker-db-rw:5432"| DB1
    DB1 -.->|"Streaming Replication"| DB2
    DB1 -.->|"Streaming Replication"| DB3
    M1 <-.->|"Erasure Coding EC:2 (6 drives)"| M2
    M2 <-.->|"Erasure Coding EC:2 (6 drives)"| M3
```

---

## 3. Passo a Passo Reprodutível (Fluxo Automatizado)

### 3.1. Antes da Apresentação: Publicação Automática das Imagens (GHCR)
A cada `push` nas branches `main` ou `master`, o workflow [ci.yml](../.github/workflows/ci.yml) constrói e publica automaticamente as imagens no GitHub Container Registry:
- `ghcr.io/victorgiuliano2162/biketracker-app:latest`
- `ghcr.io/victorgiuliano2162/biketracker-front:latest`

Após a primeira execução do workflow, marque ambos os pacotes como **Public** em **GitHub → Packages → Package settings** para que as 3 VMs façam pull sem autenticação.

### 3.2. No Laboratório: Preparar as 3 VMs
1. **3 máquinas físicas diferentes** (1 VM Ubuntu por PC do lab).
2. Configure o adaptador de rede de cada VM em **Modo Bridge** e conecte os 3 PCs no **hotspot 5 GHz do celular** (ou roteador próprio).
3. Clone este repositório nas 3 VMs.

### 3.3. Subir o Cluster k3s (Autodetecção de Rede, vIPs, Hostnames e Firewall)
1. **Na VM 1 (Nó inicial):**
   ```bash
   sudo ./k8s/scripts/install-node.sh --role init
   ```
   O script detecta automaticamente a sub-rede do celular, escolhe 2 IPs livres para `CONTROL_PLANE_VIP` e `APP_VIP`, gera o `K3S_TOKEN`, define o hostname `k3s-node-1`, libera portas no `ufw` (se ativo), configura o `~/.kube/config` e **imprime os comandos prontos para colar na VM 2 e na VM 3**.

2. **Nas VMs 2 e 3:** cole exatamente os comandos impressos pela VM 1:
   ```bash
   # VM 2
   sudo ./k8s/scripts/install-node.sh --role join --node-num 2 --cp-vip <CP_VIP> --app-vip <APP_VIP> --token <TOKEN>

   # VM 3
   sudo ./k8s/scripts/install-node.sh --role join --node-num 3 --cp-vip <CP_VIP> --app-vip <APP_VIP> --token <TOKEN>
   ```

3. Confirme os 3 nós `Ready` na VM 1:
   ```bash
   kubectl get nodes -o wide
   ```

### 3.4. Implantar a Stack, Popular o Banco (1x) e Auditar
Na **VM 1**, execute um único comando:

```bash
./k8s/scripts/deploy.sh --seed --audit
```

- Gera o `.env` automaticamente (via `setup-dev.sh`) caso ainda não exista.
- Instala MetalLB, Traefik DaemonSet (3 nós), CloudNativePG HA (3 réplicas), PostGIS, MinIO, Backend (3 réplicas), Frontend (3 réplicas) e IngressRoutes HTTP.
- Popula o banco uma única vez com [seed-data.py](scripts/seed-data.py) (se vazio).
- Executa [audit.sh](scripts/audit.sh) ao final validando os 9 requisitos (`[PASS]`).

---

## 4. Roteiro do Teste de Falha (Apresentação)

1. **Mostrar os 3 nós `Ready` e os Pods distribuídos (1 por nó):**
   ```bash
   kubectl get nodes -o wide
   kubectl get pods -n biketracker -o wide
   kubectl get pods -n biketracker -l cnpg.io/cluster=biketracker-db -L cnpg.io/instanceRole -o wide
   ```
2. **Gravar um dado pelo sistema** (pela interface web em `http://<APP_VIP>/` ou via `./k8s/scripts/test-failover.sh --check-db`).
3. **Iniciar o monitor contínuo (1 requisição por segundo no vIP):**
   ```bash
   ./k8s/scripts/test-failover.sh
   ```
   *(Equivalente ao comando oficial: `while true; do printf '%s ' "$(date +%T)"; curl -s -o /dev/null -m 2 -w '%{http_code}\n' http://<APP_VIP>/; sleep 1; done`)*
4. **Desligar uma das máquinas (ou remover o cabo de rede).**
5. **Validar recuperação em <= 60 s:** o monitor deve voltar a imprimir `200` pelo mesmo `http://<APP_VIP>/`.
6. **Confirmar persistência e nova gravação:** verificar que o dado gravado no passo 2 continua disponível e gravar um novo dado com a máquina desligada.
7. **Bônus:** religar a máquina e acompanhar com `kubectl get nodes -o wide` e `kubectl get pods -n biketracker -o wide` o cluster se recompondo automaticamente.
