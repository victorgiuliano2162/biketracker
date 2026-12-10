# BikeTracker em Kubernetes — Alta Disponibilidade em 3 Workers (k3d)

Este documento registra todo o **planejamento arquitetural**, **decisões técnicas**, **estrutura de manifestos**, **passo a passo de implantação**, **lições aprendidas durante o deploy** e os **resultados reais dos testes de failover** do projeto BikeTracker rodando em Kubernetes local com alta disponibilidade.

---

## 1. Requisitos e Planejamento Inicial

### Objetivo
Executar o BikeTracker em um cluster Kubernetes local com **3 instâncias idênticas distribuídas em 3 nós workers**, onde:
- Cada nó worker executa sua própria fatia completa da aplicação (**1 Backend Spring Boot**, **1 Frontend Angular**, **1 banco PostGIS**, **1 nó MinIO**).
- O banco de dados de **um dos workers atua como Primary (principal)**, ao qual todas as instâncias da aplicação recorrem para escrita/leitura, enquanto os outros **2 workers mantêm réplicas sincronizadas (Standby)** prontas para assumir automaticamente em caso de falha (*failover*).
- O armazenamento de objetos (**MinIO**) também possui replicação e alta disponibilidade distribuída nos 3 workers.
- O acesso local mantém `https://localhost` com certificados TLS, redirecionamento HTTP→HTTPS, proxy para `/minio/` (compatível com *presigned URLs*) e *rate limiting* em rotas de autenticação.

### Viabilidade sem Máquinas Virtuais (VMs)
- **Hardware utilizado:** Intel Core i5-1135G7 (8 threads), 23 GiB RAM, NVMe com 105 GiB livres, Linux com Docker e `kubectl`.
- **Por que não foram necessárias VMs:** o **k3d** executa o **K3s** (distribuição Kubernetes certificada e enxuta) diretamente em containers Docker compartilhando o kernel do host, eliminando o overhead de hipervisores (VirtualBox/KVM).
- **Consumo real medido com os 12 pods ativos:** **~3,07 GiB de RAM no total**:
  - `k3d-biketracker-server-0` (control-plane + Traefik + CloudNativePG Operator): ~675 MiB
  - `k3d-biketracker-agent-0` (worker 1): ~802 MiB
  - `k3d-biketracker-agent-1` (worker 2): ~806 MiB
  - `k3d-biketracker-agent-2` (worker 3): ~790 MiB
  - `k3d-biketracker-serverlb` (load balancer): ~3 MiB

---

## 2. Decisões Arquiteturais

| Componente | Escolha adotada | Justificativa |
|---|---|---|
| **Cluster local** | **k3d** (`1 server` + `3 agents`) | Mais leve em RAM que `kind`/Minikube, inclui Traefik Ingress e `local-path` StorageClass nativamente, e suporta `k3d image import` sem registry externo. |
| **Isolamento de workloads** | Label `role=worker` nos 3 agents + `nodeSelector` + `podAntiAffinity` (`required`) | Mantém `server-0` livre para o control-plane, Traefik e operador CNPG, garantindo exatamente **1 réplica de cada serviço por worker**. |
| **PostgreSQL + PostGIS HA** | **CloudNativePG (CNPG)** com `ghcr.io/cloudnative-pg/postgis:16-3.4` (`instances: 3`) | Padrão de mercado em Kubernetes para Postgres: gerencia streaming replication, cria automaticamente o Service `biketracker-db-rw` (sempre apontando para o Primary atual) e `biketracker-db-ro` (réplicas), e executa failover automático em segundos. |
| **MinIO HA** | `StatefulSet` Distributed Erasure Coding (`3 pods × 2 PVCs = 6 drives`) com `tobi312/minio:alpine` | O MinIO em HA requer no mínimo 4 drives (ativo-ativo). Com 3 pods (1 por worker) × 2 volumes cada = 6 drives (EC:2), o cluster sobrevive à perda de qualquer 1 worker mantendo **leitura e escrita** sem downtime. |
| **Backend Spring Boot** | `Deployment` com `replicas: 3`, `-Xms256m -Xmx512m`, probes em `GET /api/health` | Limite de heap adequado para 3 JVMs locais (~1,5 GiB); `deploy.sh` sobe inicialmente 1 réplica até ficar `Ready` e depois escala para 3, evitando *race condition* do Hibernate `ddl-auto=update`. |
| **Frontend Angular** | `Deployment` com `replicas: 3` | Imagem estática Nginx com SPA fallback (`try_files $uri /index.html`). |
| **Entrada / Proxy Reverso** | **Traefik `IngressRoute` + `Middleware`** (substituindo o container Nginx do `docker-compose`) | Reproduz 100% do `nginx/nginx.conf`: redirect HTTP→HTTPS, TLS com `nginx/certs`, `StripPrefix` + `Host: minio:9000` em `/minio/` e `RateLimit` (5 req/min, burst 5) em `/api/auth/login` e `/api/auth/forgot-password`. |
| **Segredos** | Gerados dinamicamente via `deploy.sh` a partir de `.env` e `nginx/certs` | Nenhum segredo (chaves RSA JWT, senhas, certificados) é versionado nos manifestos YAML. |

> **Observação sobre Cache:** o backend utiliza **Caffeine** em memória (`spring.cache.caffeine.spec`). Em modo multi-réplica, cada pod possui seu próprio cache local (TTL de 10 minutos). Para cenários de produção com invalidação estritamente compartilhada entre pods, recomenda-se migrar o cache para Redis.

---

## 3. Diagrama da Arquitetura

```mermaid
flowchart TB
    User["Navegador (https://localhost)"] --> Traefik["Traefik Ingress (k3d :80 / :443 + TLS Secret)"]

    Traefik -->|"/"| FrontSvc["Service: front (:80)"]
    Traefik -->|"/api/*"| AppSvc["Service: app (:8080)"]
    Traefik -->|"/minio/* (Host: minio:9000)"| MinioSvc["Service: minio (:9000)"]

    subgraph W0["Worker 1 (agent-0)"]
        F0["front"]
        A0["app"]
        PG0["biketracker-db-1 (PRIMARY / REPLICA)"]
        M0["minio-2 (2 PVCs)"]
    end

    subgraph W1["Worker 2 (agent-1)"]
        F1["front"]
        A1["app"]
        PG1["biketracker-db-2 (PRIMARY / REPLICA)"]
        M1["minio-0 (2 PVCs)"]
    end

    subgraph W2["Worker 3 (agent-2)"]
        F2["front"]
        A2["app"]
        PG2["biketracker-db-3 (REPLICA)"]
        M2["minio-1 (2 PVCs)"]
    end

    FrontSvc --> F0 & F1 & F2
    AppSvc --> A0 & A1 & A2
    MinioSvc --> M0 & M1 & M2

    A0 & A1 & A2 -->|"JDBC (escrita/leitura)"| PGRW["Service: biketracker-db-rw"]
    PGRW -.->|"Aponta sempre para o Primary atual"| PG0
    PG0 -.->|"Streaming Replication"| PG1
    PG0 -.->|"Streaming Replication"| PG2
    M0 <-.->|"Erasure Coding (6 drives)"| M1
    M1 <-.->|"Erasure Coding (6 drives)"| M2
    M0 <-.->|"Erasure Coding (6 drives)"| M2
```

---

## 4. Estrutura de Arquivos Criados

```text
k8s/
├── README.md                    # Referência rápida de comandos
├── k3d-config.yaml              # Definição do cluster k3d (1 server + 3 agents, portas 80/443, label role=worker)
├── namespace.yaml               # Namespace biketracker
├── postgres/
│   └── cluster.yaml             # CloudNativePG Cluster (3 instâncias PostGIS 16-3.4, usuário biketracker, postInitSQL)
├── minio/
│   └── statefulset.yaml         # MinIO Distributed (3 pods × 2 PVCs, Headless + ClusterIP Services)
├── backend/
│   ├── configmap.yaml           # URL JDBC (biketracker-db-rw), MinIO endpoint, JAVA_TOOL_OPTIONS
│   └── deployment.yaml          # Deployment (3 réplicas, podAntiAffinity, probes em /api/health) + Service
├── frontend/
│   └── deployment.yaml          # Deployment (3 réplicas, podAntiAffinity) + Service
├── ingress/
│   └── traefik.yaml             # Middlewares (HTTPS redirect, StripPrefix/Host /minio, RateLimit /api/auth) + IngressRoutes
├── dashboard/
│   └── headlamp.yaml            # Interface gráfica Web oficial CNCF (Headlamp) no namespace kube-system
└── scripts/
    ├── deploy.sh                # Bootstrap completo automatizado (idempotente)
    ├── dashboard.sh             # Gera token (24h) e abre Headlamp em http://localhost:4466
    ├── test-failover.sh         # Teste automatizado de failover derrubando o Primary
    └── teardown.sh              # Remoção limpa do cluster k3d
```

---

## 5. Como Subir, Testar e Remover o Cluster

### Pré-requisitos
- `docker` em execução
- `kubectl` instalado
- `k3d` instalado (`~/.local/bin/k3d` ou `/usr/local/bin/k3d`)
- Portas `80` e `443` livres no host (caso o `docker compose` esteja rodando, pare o container `nginx` antes)
- Arquivo `.env` na raiz do projeto (com `JWT_PRIVATE_KEY` e `JWT_PUBLIC_KEY`) e certificados em `nginx/certs/{cert.pem,key.pem}`

### 5.1. Subir toda a stack em alta disponibilidade
```bash
./k8s/scripts/deploy.sh
```
O script executa automaticamente:
1. Validação de pré-requisitos (`docker`, `kubectl`, `k3d`, `.env`, `nginx/certs`).
2. Criação do cluster `k3d` (`1 server` + `3 agents` com label `role=worker`).
3. Instalação do operador **CloudNativePG** (`v1.25.1`).
4. Build das imagens `biketracker-app:local` e `biketracker-front:local` e importação para o cluster via `k3d image import`.
5. Criação do namespace `biketracker` e dos Secrets (`biketracker-secrets`, `biketracker-db-auth`, `biketracker-tls`).
6. Provisionamento do **PostGIS HA** (3 pods) e **MinIO Distributed HA** (3 pods × 2 PVCs).
7. Deploy do **Backend** (1 → 3 réplicas) e **Frontend** (3 réplicas).
8. Aplicação do **Ingress HTTPS (Traefik)** em `https://localhost`.

### 5.2. Verificar distribuição nos 3 workers
```bash
kubectl get pods -n biketracker -o wide
```
Saída esperada (exatamente 1 `app`, 1 `front`, 1 `biketracker-db` e 1 `minio` em cada worker):
```text
NAME                     READY   STATUS    RESTARTS   NODE
app-989b4b594-bf7dg      1/1     Running   0          k3d-biketracker-agent-0
app-989b4b594-b2hrz      1/1     Running   0          k3d-biketracker-agent-1
app-989b4b594-dpfrp      1/1     Running   0          k3d-biketracker-agent-2
biketracker-db-1         1/1     Running   0          k3d-biketracker-agent-0
biketracker-db-2         1/1     Running   0          k3d-biketracker-agent-1
biketracker-db-3         1/1     Running   0          k3d-biketracker-agent-2
front-6cc7c464dc-qtxl6   1/1     Running   0          k3d-biketracker-agent-0
front-6cc7c464dc-wjfbc   1/1     Running   0          k3d-biketracker-agent-1
front-6cc7c464dc-wqntj   1/1     Running   0          k3d-biketracker-agent-2
minio-0                  1/1     Running   0          k3d-biketracker-agent-1
minio-1                  1/1     Running   0          k3d-biketracker-agent-2
minio-2                  1/1     Running   0          k3d-biketracker-agent-0
```

### 5.3. Consultar quem é o Primary e quem são as Replicas
```bash
kubectl get pods -n biketracker -l cnpg.io/cluster=biketracker-db -L role -o wide
```

### 5.4. Executar teste de failover ao vivo
```bash
./k8s/scripts/test-failover.sh
```

### 5.5. Remover o cluster quando terminar
```bash
./k8s/scripts/teardown.sh
```

---

## 6. Interfaces Gráficas e Monitoramento (Ideal para Apresentação)

### 6.1. Headlamp (Web UI no navegador)
Interface gráfica oficial da CNCF instalada em `kube-system` ([headlamp.yaml](../k8s/dashboard/headlamp.yaml)):
```bash
./k8s/scripts/dashboard.sh
```
- O script exibe um **token válido por 24h** e abre `http://localhost:4466`.
- Cole o token na tela de login do Headlamp.
- **Destaques para mostrar na apresentação:**
  - **Cluster → Nodes:** exibe `server-0` + os 3 workers (`agent-0`, `agent-1`, `agent-2`) com uso de CPU e RAM.
  - **Workloads → Pods (filtrando por namespace `biketracker`):** mostra os 12 pods distribuídos 1 por worker e permite **deletar o pod Primary com um clique** para demonstrar o failover visualmente.
  - **Map View:** grafo interativo ligando Services, Pods, Deployments, StatefulSets e Volumes.

### 6.2. k9s (Dashboard em tempo real no terminal)
```bash
k9s -n biketracker
```
- Atualiza automaticamente a cada segundo — excelente para deixar lado a lado com o navegador durante o teste de failover.
- Atalhos úteis durante a demo:
  - `:pods` — lista os 12 pods e o nó (`NODE`) onde cada um está rodando
  - `:nodes` — mostra os 4 nós do cluster
  - `:clusters` — mostra o recurso `Cluster` do CloudNativePG (qual instância é o `PRIMARY` atual)
  - `l` em cima de um pod — abre os logs em tempo real
  - `Ctrl+D` em cima do pod Primary — deleta o pod para disparar o failover ao vivo

### 6.3. Console Web do MinIO (Armazenamento S3 Distribuído)
```bash
kubectl port-forward -n biketracker svc/minio 9001:9001
```
- Acesse `http://localhost:9001` (`minioadmin` / `minioadmin123`) para visualizar os buckets (`trakker`, `trakker-previews`) e os **6 discos distribuídos nos 3 workers**.

---

## 7. Resultados Reais dos Testes Executados

### 7.1. Validação de Endpoints via Traefik HTTPS
- `http://localhost` → `308 Permanent Redirect` para `https://localhost/`
- `https://localhost` → `HTTP/2 200` (Frontend Angular)
- `https://localhost/api/health` → `{"database":"UP","minio":"UP","status":"UP"}`
- `https://localhost/minio/minio/health/live` → `HTTP/2 200` (`server: MinIO`)

### 7.2. Teste de Failover ao Vivo (PostGIS HA)
1. **Estado inicial:** `biketracker-db-1` (`agent-0`) era o **Primary**; `biketracker-db-2` (`agent-1`) e `biketracker-db-3` (`agent-2`) eram **Replicas**.
2. **Escrita pré-falha:** gravado registro `antes-do-failover-no-biketracker-db-1` na tabela `failover_test`.
3. **Injeção de falha:** `biketracker-db-1` foi deletado à força (`--grace-period=0 --force`).
4. **Tempo de failover observado:** **~4 segundos** — o CloudNativePG promoveu automaticamente `biketracker-db-2` (`agent-1`) a novo **Primary** e redirecionou o Service `biketracker-db-rw`.
5. **Integridade e disponibilidade pós-falha:**
   - O registro gravado antes da queda estava 100% presente no novo Primary `biketracker-db-2`.
   - Nova escrita (`depois-do-failover-no-biketracker-db-2`) executada imediatamente com sucesso.
   - `https://localhost/api/health` respondeu `{"database":"UP","minio":"UP","status":"UP"}` sem necessidade de reiniciar os pods do backend.
6. **Auto-recuperação:** em **23 segundos**, `biketracker-db-1` foi recriado automaticamente no `agent-0` e reintegrado ao cluster como **Replica** sincronizada.

---

## 8. Lições Aprendidas e Ajustes Feitos Durante a Implantação

Registrar estes pontos evita retrabalho em deploys futuros:

1. **Imagem do MinIO no Docker Hub:** a imagem oficial `minio/minio` retornou erro de autorização (`insufficient_scope`) no Docker Hub. Trocamos para `tobi312/minio:alpine` (a mesma já utilizada no `docker-compose.yml`), que subiu o modo Distributed (3 pods × 2 PVCs) em 13 segundos.
2. **Usuário de aplicação no CloudNativePG:** o superusuário `postgres` é criado sem senha por padrão no CNPG. Configurar um usuário dedicado (`owner: biketracker` em `cluster.yaml`, `biketracker-db-auth` com `username=biketracker`, e `SPRING_DATASOURCE_USERNAME=biketracker`) segue o padrão oficial do operador.
3. **Extensão PostGIS no banco padrão `postgres`:** no CNPG, `postInitApplicationSQL` roda apenas em bancos recém-criados pela aplicação; para o banco `postgres`, deve-se usar `postInitSQL` (`CREATE EXTENSION IF NOT EXISTS postgis;`), garantindo que o tipo `geography` exista antes do Hibernate criar a tabela `routes`.
4. **Chaves RSA JWT em `.env`:** o Docker Compose expande `\n` literais dentro de aspas duplas no `.env`, mas o `source` do Bash não. O `deploy.sh` usa `printf '%b'` para converter `\n` em quebras de linha reais antes de criar o Secret `biketracker-secrets`.
5. **Path das probes do Spring Boot:** o endpoint `/health` do Actuator está protegido pelo `SecurityConfig` (retornando `401`), enquanto `/api/health` é público (`permitAll`) e verifica tanto o PostgreSQL quanto o MinIO — por isso as `startupProbe`, `readinessProbe` e `livenessProbe` apontam para `GET /api/health`.
