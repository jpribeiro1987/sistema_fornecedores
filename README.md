# Hospital Santo Antônio — Sistema Web de Qualificação e Gestão de Fornecedores
> **Irmandade de Santo Antônio do Curvelo — A Nossa Santa Casa (Curvelo/MG)**  
> **Referência Técnica:** Ofício Nº 045/2026/TI/HSA | Resposta ao Ofício Nº 118/2026/FARM/HSA  
> **Solicitantes:** Ana Carolina Schmit de Lima (Farmacêutica RT) & Priscila Lessa (Coordenadora de Compras)  
> **Responsável Técnico TI:** Julia Gonçalves Santos (Gestor de TI / Bacharel em Administração)

---

## 🏥 Versão Limpa (Pronta para Operação Real)

Esta versão foi configurada sem dados de teste ou fornecedores fictícios, preservando a estrutura normativa completa do hospital e incluindo o **Módulo de Gestão de Usuários** para que o Administrador cadastre e gerencie a equipe interna do hospital.

---

## 🔑 Acesso Administrativo Inicial

- **URL de Acesso:** [http://localhost:8800/login](http://localhost:8800/login)
- **E-mail:** `admin`
- **Senha Inicial:** fornecida pelo responsável de TI

*(Após o primeiro acesso, utilize a aba **"Gestão de Usuários"** para cadastrar a Farmacêutica RT, Setor de Compras e novos administradores, ou alterar a senha padrão).*

---

## 👥 Módulo de Gestão de Usuários Hospitalares

O Administrador tem acesso à aba **"Gestão de Usuários"** no menu principal:
1. **Cadastrar Usuários:** Nome, E-mail corporativo, Perfil e Senha inicial.
   - **Administrador TI:** Acesso total a configurações, auditoria, backups e usuários.
   - **Farmacêutica RT:** Acompanhamento de documentos.
   - **Setor de Compras:** Gestão cadastral de cotações e fornecedores.
2. **Editar Dados & Redefinir Senha:** Alteração de dados cadastrais e redefinição de senhas.
3. **Ativar / Inativar Contas:** Bloqueio e reativação imediata de acessos.
4. **Excluir Usuários:** Remoção de acessos descontinuados.

---

## 🏢 Cadastro de Fornecedores e Pré-Cadastro Online

- **Pelo Hospital:** Pelo botão *"Novo Fornecedor"* no painel.
- **Pelo Próprio Fornecedor:** Pelo link *"Pré-Cadastro online"* na tela de login, onde a empresa preenche seus dados cadastrais e recebe login para anexar os documentos exigidos.

---

## 🚀 Como Rodar Localmente (Python)

As dependências do projeto (`reportlab`, `Pillow` e `pypdf`) estão listadas em `requirements.txt`.

### 1. Criar ambiente virtual e instalar dependências
```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 2. Iniciar o servidor
Dê duplo clique em `iniciar.bat` ou execute no terminal:
```powershell
.\.venv\Scripts\python.exe run.py
```

Acesse no navegador: **`http://localhost:8800`**.

### 3. Executar os testes automatizados
```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

---

## 🐳 Como Rodar com Docker

Requer **Docker** e **Docker Compose** instalados.

### Subir a aplicação
```powershell
docker compose up -d --build
```

Acesse no navegador: **`http://localhost:8800`**.

### Ver logs e parar
```powershell
docker compose logs -f
docker compose down
```

### Persistência de Dados e Variáveis de Ambiente
- O `docker-compose.yml` usa o volume nomeado **`hsa_fornecedores_data`** montado em `/data`, armazenando juntos o banco SQLite (em modo WAL), os uploads e os backups:
  - `HSA_DB_PATH=/data/hsa_fornecedores.db`
  - `HSA_UPLOADS_DIR=/data/uploads`
  - `HSA_BACKUPS_DIR=/data/backups`
  - `HSA_BASE_URL=http://localhost:8800` (ajuste para o IP/domínio em produção)
  - `HSA_PORTS=8800`
  - `TZ=America/Sao_Paulo`

### Migrar um banco local existente para o container (opcional)
Caso queira levar um `hsa_fornecedores.db` e `uploads/` já existentes para o volume Docker:
```powershell
docker compose up -d --no-start
docker cp hsa_fornecedores.db hsa-fornecedores:/data/hsa_fornecedores.db
docker cp uploads/. hsa-fornecedores:/data/uploads/
docker compose run --rm -u root --entrypoint sh hsa-fornecedores -c "chown -R appuser:appuser /data"
docker compose start
```

---

## 🐧 Instalação em Servidor Ubuntu com Docker

### 1. Atualizar o sistema e instalar Docker + Docker Compose
```bash
sudo apt update && sudo apt upgrade -y
sudo apt install -y ca-certificates curl git

sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc

echo \
  "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu \
  $(. /etc/os-release && echo "$VERSION_CODENAME") stable" | \
  sudo tee /etc/apt/sources.list.d/docker.list > /dev/null

sudo apt update
sudo apt install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"
```
> Após `usermod -aG docker`, saia e entre novamente na sessão SSH (ou rode `newgrp docker`) para executar `docker` sem `sudo`.

### 2. Clonar o repositório
```bash
sudo mkdir -p /opt/hsa-fornecedores
sudo chown "$USER":"$USER" /opt/hsa-fornecedores
git clone https://github.com/jpribeiro1987/sistema_fornecedores.git /opt/hsa-fornecedores
cd /opt/hsa-fornecedores
```

### 3. Configurar URL base (opcional, recomendado em produção)
Crie um arquivo `.env` na pasta `/opt/hsa-fornecedores` informando o IP ou domínio do servidor:
```bash
cat <<'EOF' > /opt/hsa-fornecedores/.env
HSA_BASE_URL=http://IP_DO_SERVIDOR:8800
EOF
```

### 4. Subir a aplicação
```bash
docker compose up -d --build
```

### 5. Liberar a porta 8800 no firewall (se o UFW estiver ativo)
```bash
sudo ufw allow 8800/tcp
sudo ufw status
```

### 6. Validar o funcionamento
```bash
docker compose ps
docker compose logs -f --tail=50
curl -i http://localhost:8800/api/auth/me
```
Acesse no navegador: **`http://IP_DO_SERVIDOR:8800`**.

### 7. Atualizar no futuro (novo deploy)
```bash
cd /opt/hsa-fornecedores
git pull origin main
docker compose up -d --build
```
Os dados em `/data` (banco SQLite, uploads e backups) permanecem preservados no volume `hsa_fornecedores_data`.
