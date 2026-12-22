"""
Database module for Hospital Santo Antônio - Sistema de Gestão de Fornecedores
Versão Limpa (Produção/Operação Real) - Sem dados de teste fictícios.
"""
import base64
import hmac
import os
import sqlite3
import hashlib
import zipfile
import tempfile
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.environ.get("HSA_DB_PATH") or os.path.join(BASE_DIR, "hsa_fornecedores.db")
UPLOADS_DIR = os.environ.get("HSA_UPLOADS_DIR") or os.path.join(BASE_DIR, "uploads")

def get_db_connection():
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    # timeout: espera até 30s por um bloqueio antes de falhar com "database is locked"
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    # WAL permite leitura enquanto outra conexão grava
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn

PBKDF2_ITERATIONS = 310_000
LEGACY_STATIC_SALT = "hsa_curvelo_salt_2026"

def _legacy_hash_password(password: str) -> str:
    return hashlib.sha256((password + LEGACY_STATIC_SALT).encode('utf-8')).hexdigest()

def hash_password(password: str) -> str:
    """Gera hash PBKDF2-HMAC-SHA256 com salt aleatório por usuário."""
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, PBKDF2_ITERATIONS)
    salt_b64 = base64.b64encode(salt).decode('ascii')
    dk_b64 = base64.b64encode(dk).decode('ascii')
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt_b64}${dk_b64}"

def verify_password(password: str, stored_hash: str) -> tuple:
    """Verifica a senha em tempo constante. Retorna (valida, precisa_rehash).
    Suporta o formato legado SHA-256 para migração transparente no próximo login."""
    if not stored_hash or not isinstance(password, str):
        return False, False
    if stored_hash.startswith("pbkdf2_sha256$"):
        try:
            _, iter_str, salt_b64, dk_b64 = stored_hash.split("$", 3)
            iterations = int(iter_str)
            salt = base64.b64decode(salt_b64)
            expected = base64.b64decode(dk_b64)
            actual = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, iterations)
            valid = hmac.compare_digest(actual, expected)
            return valid, (valid and iterations < PBKDF2_ITERATIONS)
        except Exception:
            return False, False
    # Compatibilidade com hashes legados SHA-256
    legacy_expected = _legacy_hash_password(password)
    valid = hmac.compare_digest(stored_hash, legacy_expected)
    return valid, valid

def backup_database(dest_path: str):
    """Backup consistente do SQLite (seguro com WAL e com o banco em uso)."""
    src = sqlite3.connect(DB_PATH, timeout=30)
    dst = sqlite3.connect(dest_path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()

def backup_completo(dest_zip: str):
    """Gera um .zip com o banco (cópia segura) + a pasta uploads/ (documentos dos fornecedores)."""
    with tempfile.TemporaryDirectory() as tmp:
        db_tmp = os.path.join(tmp, "hsa_fornecedores.db")
        backup_database(db_tmp)
        with zipfile.ZipFile(dest_zip, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(db_tmp, "hsa_fornecedores.db")
            if os.path.isdir(UPLOADS_DIR):
                for raiz, _, arquivos in os.walk(UPLOADS_DIR):
                    for nome in arquivos:
                        caminho = os.path.join(raiz, nome)
                        z.write(caminho, os.path.join("uploads", os.path.relpath(caminho, UPLOADS_DIR)))        

def recalcular_status_fornecedor(cur, supplier_id):
    """Ajusta a situação do fornecedor conforme os documentos:
    nenhum documento -> 'irregular'; qualquer documento vencido -> 'irregular';
    ao menos um documento e nenhum vencido -> 'regular'.
    Fornecedores 'inativo' ou 'pendente' não são alterados.
    O commit fica a cargo de quem chamou. Retorna o novo status, ou None se nada mudou."""
    supplier_id = int(supplier_id)
    cur.execute("SELECT status FROM suppliers WHERE id = ?", (supplier_id,))
    row = cur.fetchone()
    if not row or row['status'] in ('inativo', 'pendente'):
        return None

    hoje = datetime.now().strftime("%Y-%m-%d")
    cur.execute("SELECT COUNT(*) AS total FROM documents WHERE supplier_id = ?", (supplier_id,))
    total_docs = cur.fetchone()['total']
    cur.execute("SELECT COUNT(*) AS n FROM documents WHERE supplier_id = ? AND data_vencimento < ?",
                (supplier_id, hoje))
    vencidos = cur.fetchone()['n']
    novo = 'irregular' if total_docs == 0 or vencidos > 0 else 'regular'

    if novo != row['status']:
        cur.execute("UPDATE suppliers SET status = ?, updated_at = ? WHERE id = ?",
                    (novo, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), supplier_id))
        return novo
    return None

def init_db(reset: bool = False):
    if reset and os.path.exists(DB_PATH):
        os.remove(DB_PATH)

    conn = get_db_connection()
    cur = conn.cursor()
    
    cur.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        email TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        role TEXT NOT NULL, -- 'admin', 'farmacia', 'compras', 'fornecedor', 'visualizacao'
        supplier_id INTEGER NULL,
        active INTEGER DEFAULT 1,
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS suppliers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        razao_social TEXT NOT NULL,
        nome_fantasia TEXT,
        cnpj TEXT UNIQUE NOT NULL,
        inscricao_estadual TEXT,
        email TEXT NOT NULL,
        telefone TEXT,
        contato_responsavel TEXT,
        categoria TEXT NOT NULL,
        endereco TEXT,
        cidade TEXT DEFAULT 'Curvelo',
        uf TEXT DEFAULT 'MG',
        cep TEXT,
        status TEXT DEFAULT 'regular', -- 'regular', 'irregular', 'pendente', 'inativo'
        observacoes TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS document_types (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT UNIQUE NOT NULL,
        name TEXT NOT NULL,
        description TEXT,
        is_mandatory INTEGER DEFAULT 1,
        default_validity_days INTEGER DEFAULT 365,
        target_category TEXT DEFAULT 'todos'
    );

    CREATE TABLE IF NOT EXISTS documents (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        supplier_id INTEGER NOT NULL,
        doc_type_code TEXT NOT NULL,
        title TEXT NOT NULL,
        file_path TEXT NOT NULL,
        file_name TEXT NOT NULL,
        file_size INTEGER NOT NULL,
        mime_type TEXT NOT NULL,
        data_emissao TEXT NOT NULL,
        data_vencimento TEXT NOT NULL,
        status_validacao TEXT DEFAULT 'em_analise', -- 'aprovado', 'rejeitado', 'em_analise'
        motivo_rejeicao TEXT,
        uploaded_by_user_id INTEGER,
        validated_by_user_id INTEGER,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY (supplier_id) REFERENCES suppliers(id) ON DELETE CASCADE,
        FOREIGN KEY (doc_type_code) REFERENCES document_types(code)
    );

    CREATE TABLE IF NOT EXISTS notification_settings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        days_before_1 INTEGER DEFAULT 30,
        days_before_2 INTEGER DEFAULT 15,
        days_before_3 INTEGER DEFAULT 7,
        smtp_host TEXT DEFAULT 'smtp.hospitalsantoantonio.org.br',
        smtp_port INTEGER DEFAULT 587,
        smtp_user TEXT DEFAULT 'alertas@hospitalsantoantonio.org.br',
        smtp_password TEXT DEFAULT '',
        smtp_from TEXT DEFAULT 'Sistema de Fornecedores HSA <alertas@hospitalsantoantonio.org.br>',
        notify_compras_email TEXT DEFAULT 'compras@hospitalsantoantonio.org.br',
        notify_farmacia_email TEXT DEFAULT 'farmacia@hospitalsantoantonio.org.br',
        enable_live_smtp INTEGER DEFAULT 0,
        last_cron_run TEXT
    );

    CREATE TABLE IF NOT EXISTS notifications_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        supplier_id INTEGER,
        document_id INTEGER,
        recipient_email TEXT NOT NULL,
        recipient_type TEXT NOT NULL,
        subject TEXT NOT NULL,
        body_html TEXT NOT NULL,
        alert_type TEXT NOT NULL,
        status TEXT DEFAULT 'enviado',
        sent_at TEXT NOT NULL,
        FOREIGN KEY (supplier_id) REFERENCES suppliers(id) ON DELETE SET NULL,
        FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE SET NULL
    );

    CREATE TABLE IF NOT EXISTS audit_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        user_name TEXT,
        action TEXT NOT NULL,
        details TEXT NOT NULL,
        ip_address TEXT,
        created_at TEXT NOT NULL,
        category TEXT,
        entity_type TEXT,
        entity_id INTEGER,
        metadata TEXT
    );

    -- Índices do motor CRON: varredura de vencimentos, agregação por fornecedor
    -- e deduplicação de alertas do dia.
    CREATE INDEX IF NOT EXISTS idx_documents_vencimento ON documents(data_vencimento);
    CREATE INDEX IF NOT EXISTS idx_documents_supplier ON documents(supplier_id);
    CREATE INDEX IF NOT EXISTS idx_notifications_doc_tipo ON notifications_log(document_id, alert_type, sent_at);
    CREATE INDEX IF NOT EXISTS idx_notifications_sent ON notifications_log(sent_at, status);

    CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_logs(created_at DESC, id DESC);
    CREATE INDEX IF NOT EXISTS idx_audit_action_created ON audit_logs(action, created_at DESC);
    CREATE INDEX IF NOT EXISTS idx_audit_user_created ON audit_logs(user_id, created_at DESC);
    -- idx_audit_entity é criado após a migração das colunas (bancos antigos ainda
    -- não têm entity_type/entity_id quando este script roda).

    -- Imutabilidade: UPDATE é sempre proibido; DELETE só é permitido para ações
    -- temporárias já fora da retenção (mesma regra de cron.arquivar_logs_expirados,
    -- que arquiva em CSV antes de apagar). Protege contra edição acidental via app;
    -- quem tem acesso direto ao arquivo .db ainda pode remover os triggers.
    CREATE TRIGGER IF NOT EXISTS audit_logs_sem_update
    BEFORE UPDATE ON audit_logs
    BEGIN
        SELECT RAISE(ABORT, 'audit_logs é imutável: UPDATE proibido');
    END;

    CREATE TRIGGER IF NOT EXISTS audit_logs_sem_delete
    BEFORE DELETE ON audit_logs
    WHEN NOT (
        (OLD.action IN ('LOGIN', 'LOGOUT', 'CRON_MONITORAMENTO')
            AND OLD.created_at < datetime('now', 'localtime', '-180 days'))
        OR (OLD.action = 'BACKUP_SEMANAL'
            AND OLD.created_at < datetime('now', 'localtime', '-365 days'))
    )
    BEGIN
        SELECT RAISE(ABORT, 'audit_logs é imutável: exclusão fora da retenção proibida');
    END;

    CREATE TABLE IF NOT EXISTS backups (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        filename TEXT NOT NULL,
        size_bytes INTEGER NOT NULL,
        type TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    """)

    conn.commit()

    # Migração: coluna que obriga a troca de senha no próximo login
    cols = [r['name'] for r in cur.execute("PRAGMA table_info(users)").fetchall()]
    if 'must_change_password' not in cols:
        cur.execute("ALTER TABLE users ADD COLUMN must_change_password INTEGER DEFAULT 0")

    # Migração: colunas estruturadas da auditoria (categoria, entidade, metadados)
    cols_audit = [r['name'] for r in cur.execute("PRAGMA table_info(audit_logs)").fetchall()]
    for coluna, tipo in (('category', 'TEXT'), ('entity_type', 'TEXT'),
                         ('entity_id', 'INTEGER'), ('metadata', 'TEXT')):
        if coluna not in cols_audit:
            cur.execute(f"ALTER TABLE audit_logs ADD COLUMN {coluna} {tipo}")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_audit_entity ON audit_logs(entity_type, entity_id, created_at DESC)")
    conn.commit()
    # Quem ainda usa a senha padrão legada do administrador é obrigado a trocar
    cur.execute("UPDATE users SET must_change_password = 1 WHERE password_hash = ?",
                (_legacy_hash_password("admin123"),))
    conn.commit()

    # Tipos Normativos de Documentos Oficiais Exigidos pelo Hospital
    cur.execute("SELECT COUNT(*) as count FROM document_types")
    if cur.fetchone()['count'] == 0:
        doc_types = [
            ("ALVARA_SANITARIO", "Alvará Sanitário / Licença VISA", "Licença Sanitária de Funcionamento expedida pela Vigilância Sanitária Municipal/Estadual.", 1, 365, "todos"),
            ("AFE_ANVISA", "AFE - Autorização de Funcionamento de Empresa", "Publicação no D.O.U. da concessão da AFE pela ANVISA.", 1, 730, "Medicamentos e Psicotrópicos,Materiais Médico-Hospitalares"),
            ("AE_ANVISA", "AE - Autorização Especial (Psicotrópicos)", "Autorização Especial da ANVISA para comercialização de substâncias e medicamentos controlados.", 0, 730, "Medicamentos e Psicotrópicos"),
            ("CERTIDAO_REGULARIDADE", "Certidão de Regularidade Técnica (CRF/CRM)", "Certidão de regularidade do Responsável Técnico expedida pelo conselho de classe.", 1, 365, "Medicamentos e Psicotrópicos,Materiais Médico-Hospitalares"),
            ("CND_FEDERAL", "Certidão Conjunta Negativa da Receita Federal / PGFN", "Certidão relativa aos tributos federais e à dívida ativa da União.", 1, 180, "todos"),
            ("CRF_FGTS", "Certificado de Regularidade do FGTS (CRF Caixa)", "Comprovante de regularidade com o Fundo de Garantia do Tempo de Serviço.", 1, 30, "todos"),
            ("CNDT_TRABALHISTA", "Certidão Negativa de Débitos Trabalhistas (CNDT)", "Certidão emitida pelo Tribunal Superior do Trabalho comprovando inexistência de débitos.", 1, 180, "todos"),
            ("CONTRATO_SOCIAL", "Contrato Social / Última Alteração Consolidada", "Ato constitutivo registrado na Junta Comercial ou Cartório.", 1, 1095, "todos")
        ]
        cur.executemany("""
            INSERT INTO document_types (code, name, description, is_mandatory, default_validity_days, target_category)
            VALUES (?, ?, ?, ?, ?, ?)
        """, doc_types)
        conn.commit()

    # Parâmetros Padrão do Motor de Notificações
    cur.execute("SELECT COUNT(*) as count FROM notification_settings")
    if cur.fetchone()['count'] == 0:
        cur.execute("""
            INSERT INTO notification_settings (
                days_before_1, days_before_2, days_before_3,
                smtp_host, smtp_port, smtp_user, smtp_password,
                smtp_from, notify_compras_email, notify_farmacia_email, enable_live_smtp
            ) VALUES (30, 15, 7, 'smtp.hospitalsantoantonio.org.br', 587, 'alertas@hospitalsantoantonio.org.br', '', 'Sistema de Fornecedores HSA <alertas@hospitalsantoantonio.org.br>', 'compras@hospitalsantoantonio.org.br', 'farmacia@hospitalsantoantonio.org.br', 0)
        """)
        conn.commit()

    # Migração (uma única vez): o login do administrador principal passa a ser
    # apenas "admin". Aplica-se somente enquanto o endereço antigo ainda
    # existe; após a troca, esta condição não se repete.
    cur.execute("SELECT id FROM users WHERE LOWER(email) = LOWER(?) AND role = 'admin'",
                ("admin@hospitalsantoantonio.org.br",))
    _admin_antigo = cur.fetchone()
    cur.execute("SELECT id FROM users WHERE LOWER(email) = LOWER(?)", ("admin",))
    _admin_novo = cur.fetchone()
    if _admin_antigo and not _admin_novo:
        cur.execute(
            "UPDATE users SET email = ?, password_hash = ?, must_change_password = 0 WHERE id = ?",
            ("admin", hash_password("admin123"), _admin_antigo['id']))
        conn.commit()

    # Usuário Administrador Inicial (Mestre) para Acesso e Cadastro de Usuários
    cur.execute("SELECT COUNT(*) as count FROM users")
    if cur.fetchone()['count'] == 0:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cur.execute("""
            INSERT INTO users (name, email, password_hash, role, supplier_id, active, created_at, must_change_password)
            VALUES (?, ?, ?, 'admin', NULL, 1, ?, 0)
        """, ("Administrador TI / HSA", "admin", hash_password("admin123"), now))
        admin_id = cur.lastrowid

        cur.execute("""
            INSERT INTO audit_logs (user_id, user_name, action, details, ip_address, created_at, category)
            VALUES (?, ?, 'SISTEMA_INICIALIZADO', 'Base de dados inicializada limpa para operação real.', '127.0.0.1', ?, 'sistema')
        """, (admin_id, "Administrador TI / HSA", now))
        conn.commit()

    conn.close()

if __name__ == "__main__":
    init_db()
    print("Database initialized (clean mode).")
