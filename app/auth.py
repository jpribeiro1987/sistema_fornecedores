"""
Authentication and Session Management for Hospital Santo Antônio
Provides password validation, token sessions, and role-based permissions.
"""
import json
import secrets
import time
from typing import Optional, Dict
from app.database import get_db_connection, hash_password, verify_password

# In-memory session store: token -> user dict
SESSIONS: Dict[str, dict] = {}
SESSION_EXPIRY_SECONDS = 86400 * 7 # 7 days

def authenticate_user(email: str, password_plain: str) -> Optional[dict]:
    """Authenticates email and password, returning user data dict if valid.
    Transparently upgrades legacy SHA-256 hashes to PBKDF2-HMAC-SHA256."""
    conn = get_db_connection()
    cur = conn.cursor()

    cur.execute("""
        SELECT id, name, email, role, supplier_id, active, must_change_password, password_hash
        FROM users
        WHERE LOWER(email) = LOWER(?) AND active = 1
    """, (email.strip(),))
    row = cur.fetchone()
    if not row:
        conn.close()
        return None

    valid, needs_rehash = verify_password(password_plain, row['password_hash'])
    if not valid:
        conn.close()
        return None

    if needs_rehash:
        try:
            cur.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                        (hash_password(password_plain), row['id']))
            conn.commit()
        except Exception:
            pass

    conn.close()
    user_dict = dict(row)
    user_dict.pop('password_hash', None)
    return user_dict

def create_session(user_dict: dict) -> str:
    """Creates a new cryptographically secure session token for the user."""
    token = secrets.token_urlsafe(32)
    SESSIONS[token] = {
        "user": user_dict,
        "created_at": time.time()
    }
    return token

def get_session_user(token: str) -> Optional[dict]:
    """Retrieves authenticated user from token if not expired."""
    if not token or token not in SESSIONS:
        return None
    
    sess = SESSIONS[token]
    if time.time() - sess["created_at"] > SESSION_EXPIRY_SECONDS:
        del SESSIONS[token]
        return None
    
    return sess["user"]

def destroy_session(token: str):
    """Logs out user by destroying token."""
    if token in SESSIONS:
        del SESSIONS[token]

def destroy_user_sessions(user_id: int, keep_token: Optional[str] = None):
    """Invalidates all active sessions for a given user (optionally keeping one)."""
    to_remove = [
        tok for tok, sess in list(SESSIONS.items())
        if sess.get("user", {}).get("id") == user_id and tok != keep_token
    ]
    for tok in to_remove:
        SESSIONS.pop(tok, None)

# Categoria de cada ação de auditoria (usada no filtro da tela; inferida quando
# o chamador não informa explicitamente).
CATEGORIAS_ACAO = {
    "LOGIN": "seguranca", "LOGIN_FALHA": "seguranca", "LOGOUT": "seguranca",
    "ALTERAR_SENHA": "seguranca",
    "CRIAR_FORNECEDOR": "cadastro", "EDITAR_FORNECEDOR": "cadastro",
    "ALTERAR_STATUS_FORNECEDOR": "cadastro", "EXCLUSAO_FORNECEDOR": "cadastro",
    "PRE_CADASTRO": "cadastro",
    "CRIAR_USUARIO": "usuario", "EDITAR_USUARIO": "usuario",
    "ALTERAR_STATUS_USUARIO": "usuario", "EXCLUSAO_USUARIO": "usuario",
    "UPLOAD_DOCUMENTO": "documento", "SUBSTITUIR_DOCUMENTO": "documento",
    "EXCLUSAO_DOCUMENTO": "documento", "VALIDACAO_DOCUMENTO": "documento",
    "DOWNLOAD_DOCUMENTO": "documento",
    "BACKUP_MANUAL": "backup", "BACKUP_SEMANAL": "backup",
    "EXCLUSAO_BACKUP": "backup", "DOWNLOAD_BACKUP": "backup",
    "EXPORTACAO_FORNECEDORES_CSV": "exportacao", "EXPORTACAO_FORNECEDORES_PDF": "exportacao",
    "EXPORTACAO_DOCUMENTOS_PDF": "exportacao", "EXPORTACAO_DOSSIER_FORNECEDOR": "exportacao",
    "EXPORTACAO_AUDITORIA_CSV": "exportacao",
    "CRON_MONITORAMENTO": "sistema", "SISTEMA_INICIALIZADO": "sistema",
    "CONFIGURACOES_SISTEMA": "sistema", "TESTE_SMTP": "sistema",
}


def categoria_acao(action: str) -> str:
    """Categoria da ação para filtros; ações desconhecidas caem em 'outros'."""
    return CATEGORIAS_ACAO.get(action, "outros")


def _fmt_valor(v) -> str:
    if v is None or v == "":
        return "—"
    s = str(v)
    return s if len(s) <= 80 else s[:77] + "…"


def diff_metadata(antes: dict, depois: dict, ignorar=()) -> dict:
    """Compara dois registros e devolve {campo: {'de': valor_antigo, 'para': valor_novo}}
    apenas com os campos alterados. `ignorar` exclui campos sensíveis (ex.: senhas)."""
    ignorar = set(ignorar)
    diff = {}
    for campo, novo in depois.items():
        if campo in ignorar:
            continue
        antigo = (antes or {}).get(campo)
        if antigo != novo:
            diff[campo] = {"de": antigo, "para": novo}
    return diff


def resumo_diff(diff: dict, max_campos: int = 6) -> str:
    """Resumo legível do diff para compor o campo `details`."""
    if not diff:
        return "sem alterações de campos"
    partes = [f"{campo}: {_fmt_valor(d['de'])} → {_fmt_valor(d['para'])}"
              for campo, d in list(diff.items())[:max_campos]]
    if len(diff) > max_campos:
        partes.append(f"(+{len(diff) - max_campos} campo(s))")
    return "; ".join(partes)


def log_audit(user_id: Optional[int], user_name: Optional[str], action: str, details: str,
              ip: str = "127.0.0.1", conn=None, entity_type: Optional[str] = None,
              entity_id: Optional[int] = None, metadata=None, category: Optional[str] = None):
    """Inserts an immutable audit log entry.

    Se `conn` for informada, usa a MESMA conexão/transação do chamador (o commit fica
    a cargo dele). Isso evita o erro "database is locked", que ocorria quando uma
    segunda conexão tentava gravar enquanto a primeira já tinha uma gravação pendente.

    `entity_type`/`entity_id` identificam o objeto afetado (ex.: 'supplier', 42) e
    `metadata` guarda o contexto estruturado (diff antes/depois, valores antigos).
    """
    from datetime import datetime
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    meta_json = None
    if metadata is not None:
        meta_json = metadata if isinstance(metadata, str) else json.dumps(
            metadata, ensure_ascii=False, default=str)
    own_conn = conn is None
    if own_conn:
        conn = get_db_connection()
    try:
        conn.execute("""
            INSERT INTO audit_logs (user_id, user_name, action, details, ip_address, created_at,
                                    category, entity_type, entity_id, metadata)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (user_id, user_name or "Sistema", action, details, ip, now_str,
              category or categoria_acao(action), entity_type,
              int(entity_id) if entity_id is not None else None, meta_json))
        if own_conn:
            conn.commit()
    finally:
        if own_conn:
            conn.close()
