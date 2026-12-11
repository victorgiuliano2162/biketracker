# Guia Rápido — Comandos Exatos (Copiar e Colar)

> **Pré-requisito nas 3 VMs Ubuntu:** adaptador de rede em **Modo Bridge**, conectadas na **rede Wi-Fi 5 GHz do celular** (em casa: 2 VMs em um notebook + 1 VM no outro; na faculdade: 1 VM em cada PC).

---

## 0. Uma vez no GitHub (após dar `git push`)

O GitHub Actions (`.github/workflows/ci.yml`) já faz o build e publica automaticamente as duas imagens no GHCR a cada `push` em `master`/`main`:
- `ghcr.io/victorgiuliano2162/biketracker-app:latest`
- `ghcr.io/victorgiuliano2162/biketracker-front:latest`

> **Importante (fazer 1x após o primeiro workflow verde):** no GitHub, acesse seu perfil → **Packages** → abra `biketracker-app` e `biketracker-front` → **Package settings** → **Change visibility** → **Public** (assim as 3 VMs baixam sem precisar de login).

---

## 1. Instalar dependências e baixar o repositório (nas 3 VMs)

Execute os mesmos comandos na **VM 1**, **VM 2** e **VM 3**:

```bash
sudo apt update && sudo apt install -y git curl openssl python3 ca-certificates
git clone https://github.com/victorgiuliano2162/biketracker.git
cd biketracker
```

---

## 2. Subir o cluster k3s (3 Servers)

### Na VM 1 (Nó inicial)

```bash
sudo ./k8s/scripts/install-node.sh --role init
```

> Ao terminar, a VM 1 vai imprimir **dois comandos prontos** (com os IPs e o token gerados automaticamente).
> Se fechar o terminal da VM 1 e precisar consultar o token ou os IPs novamente, rode na VM 1:
> ```bash
> cat k8s/cluster.env
> ```

### Na VM 2 e na VM 3

Cole exatamente o comando que a VM 1 imprimiu para cada uma:

```bash
# Exemplo na VM 2:
sudo ./k8s/scripts/install-node.sh --role join --node-num 2 --cp-vip <CP_VIP> --app-vip <APP_VIP> --token <TOKEN>

# Exemplo na VM 3:
sudo ./k8s/scripts/install-node.sh --role join --node-num 3 --cp-vip <CP_VIP> --app-vip <APP_VIP> --token <TOKEN>
```

### Conferir os 3 nós (na VM 1)

```bash
kubectl get nodes -o wide
```

*(Aguarde os 3 aparecerem como `Ready`.)*

---

## 3. Rodar o sistema, popular o banco e auditar (na VM 1)

```bash
./k8s/scripts/deploy.sh --seed --audit
```

Ver o endereço de acesso do sistema:

```bash
grep APP_VIP k8s/cluster.env
```

- **Sistema Web:** `http://<APP_VIP>/`
- **Login de teste (criado pelo `--seed`):** `lucas@biketracker.com` / `Tracker2026!`

---

## 4. Avaliar e executar o teste de falha (Apresentação)

### 4.1. Auditoria automática de todos os requisitos

```bash
./k8s/scripts/audit.sh
```

### 4.2. Mostrar os 3 nós e os Pods distribuídos (1 por nó)

```bash
kubectl get nodes -o wide
kubectl get pods -n biketracker -o wide
kubectl get pods -n biketracker -l cnpg.io/cluster=biketracker-db -L cnpg.io/instanceRole -o wide
```

### 4.3. Gravar dado antes da falha

Cadastre algo pela interface web (`http://<APP_VIP>/`) **ou** rode:

```bash
./k8s/scripts/test-failover.sh --check-db
```

### 4.4. Deixar o monitor rodando (em outro terminal)

```bash
./k8s/scripts/test-failover.sh
```

*(Ele executa `curl` a cada 1 segundo em `http://<APP_VIP>/` imprimindo `200`.)*

### 4.5. Derrubar 1 VM e validar recuperação (<= 60 s)

1. Desligue uma das VMs (ou tire o cabo / desconecte o Wi-Fi).
2. Acompanhe o monitor voltar a imprimir **`200`** em no máximo 60 segundos.
3. Com a VM ainda desligada, confirme que o dado anterior continua lá e grave um novo dado pela web ou com:
   ```bash
   ./k8s/scripts/test-failover.sh --check-db
   ```
4. **Bônus:** religue a VM e acompanhe o cluster se recompor sozinho:
   ```bash
   watch -n 2 kubectl get nodes,pods -n biketracker -o wide
   ```

---

## Resetar uma VM do zero (se algo der errado)

```bash
sudo /usr/local/bin/k3s-uninstall.sh
```
