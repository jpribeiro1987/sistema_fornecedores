"""
Web Server and REST API for Hospital Santo Antônio - Gestão de Fornecedores
Built with Python standard library http.server, supporting modern SPA frontend,
file uploads, REST endpoints, and security controls.
"""
import os
import re
import json
import email
import time
import threading
import urllib.parse
import mimetypes
import csv
import io
from http.server import HTTPServer, BaseHTTPRequestHandler
from datetime import datetime, date, timedelta
from typing import Optional

from app.database import get_db_connection, BASE_DIR, hash_password, recalcular_status_fornecedor
from app.auth import (authenticate_user, create_session, get_session_user, destroy_session,
                      destroy_user_sessions, log_audit, SESSIONS, diff_metadata, resumo_diff)
from app.cron import iniciar_cron_manual

MAX_JSON_BYTES = 2 * 1024 * 1024       # 2 MB
MAX_UPLOAD_BYTES = 20 * 1024 * 1024    # 20 MB

_LOGIN_FAILURES: dict = {}
_LOGIN_LOCK = threading.Lock()
LOGIN_WINDOW_SECONDS = 300   # 5 minutos
LOGIN_MAX_ATTEMPTS = 10      # tentativas falhas por IP+email na janela


def _login_rate_limited(ip: str, email_addr: str) -> bool:
    key = (ip, (email_addr or "").strip().lower())
    now = time.time()
    with _LOGIN_LOCK:
        attempts = [t for t in _LOGIN_FAILURES.get(key, []) if now - t < LOGIN_WINDOW_SECONDS]
        _LOGIN_FAILURES[key] = attempts
        return len(attempts) >= LOGIN_MAX_ATTEMPTS


def _record_login_failure(ip: str, email_addr: str):
    key = (ip, (email_addr or "").strip().lower())
    now = time.time()
    with _LOGIN_LOCK:
        attempts = [t for t in _LOGIN_FAILURES.get(key, []) if now - t < LOGIN_WINDOW_SECONDS]
        attempts.append(now)
        _LOGIN_FAILURES[key] = attempts
        # Evita crescimento ilimitado em memória
        if len(_LOGIN_FAILURES) > 5000:
            stale = [k for k, v in _LOGIN_FAILURES.items() if not v or now - v[-1] >= LOGIN_WINDOW_SECONDS]
            for k in stale:
                _LOGIN_FAILURES.pop(k, None)


def _clear_login_failures(ip: str, email_addr: str):
    key = (ip, (email_addr or "").strip().lower())
    with _LOGIN_LOCK:
        _LOGIN_FAILURES.pop(key, None)


def _sanitize_csv_cell(value):
    """Previne injeção de fórmulas (CSV Injection) em planilhas (Excel/Calc)."""
    if value is None:
        return ""
    s = str(value)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


def _safe_join(base_dir: str, filename: str) -> Optional[str]:
    """Garante que o caminho resolvido permaneça estritamente dentro de base_dir."""
    if not filename:
        return None
    base_real = os.path.realpath(base_dir)
    clean_name = os.path.basename(filename)
    if not clean_name or clean_name in (".", ".."):
        return None
    candidate = os.path.realpath(os.path.join(base_real, clean_name))
    try:
        if os.path.commonpath([base_real, candidate]) != base_real:
            return None
    except ValueError:
        return None
    return candidate


def _sanitize_upload_filename(raw_name: str) -> str:
    """Remove diretórios e caracteres especiais do nome do arquivo enviado."""
    base = os.path.basename(raw_name or "arquivo")
    stem, ext = os.path.splitext(base)
    stem_clean = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-") or "documento"
    return f"{stem_clean[:80]}{ext.lower()}"


def _validate_file_magic(data: bytes, ext: str) -> bool:
    """Confere a assinatura binária (magic bytes) para PDF, JPG e PNG."""
    if not data:
        return False
    if ext == ".pdf":
        return data.startswith(b"%PDF-")
    if ext in (".jpg", ".jpeg"):
        return data.startswith(b"\xff\xd8\xff")
    if ext == ".png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    return False


def _data_param(valor: str, fim_do_dia: bool = False):
    """Normaliza ?from=/?to= (YYYY-MM-DD ou datetime) para 'YYYY-MM-DD HH:MM:SS'."""
    v = (valor or "").strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}(:\d{2})?)?$", v):
        return None
    v = v.replace("T", " ")
    if len(v) == 10:
        return v + (" 23:59:59" if fim_do_dia else " 00:00:00")
    if len(v) == 16:
        return v + (":59" if fim_do_dia else ":00")
    return v


def montar_filtro_auditoria(query) -> tuple:
    """Monta o WHERE da listagem/exportação de auditoria a partir dos query params.
    Retorna (sql_where, params). CRON_MONITORAMENTO fica oculto por padrão
    (include_system=1 ou action=CRON_MONITORAMENTO explícito o inclui)."""
    def q(nome):
        return query.get(nome, [''])[0].strip()

    conds, params = [], []
    action = q('action')
    if action:
        conds.append("action = ?")
        params.append(action)
    elif q('include_system') != '1':
        conds.append("action != 'CRON_MONITORAMENTO'")

    if q('category'):
        conds.append("category = ?")
        params.append(q('category'))
    if q('user_id').isdigit():
        conds.append("user_id = ?")
        params.append(int(q('user_id')))
    elif q('user'):
        conds.append("user_name LIKE ?")
        params.append(f"%{q('user')}%")
    if q('entity_type'):
        conds.append("entity_type = ?")
        params.append(q('entity_type'))
    if q('entity_id').isdigit():
        conds.append("entity_id = ?")
        params.append(int(q('entity_id')))

    busca = q('q') or q('search')
    if busca:
        conds.append("(details LIKE ? OR user_name LIKE ? OR action LIKE ?)")
        params.extend([f"%{busca}%"] * 3)

    de, ate = _data_param(q('from')), _data_param(q('to'), fim_do_dia=True)
    if de:
        conds.append("created_at >= ?")
        params.append(de)
    if ate:
        conds.append("created_at <= ?")
        params.append(ate)

    return ((" WHERE " + " AND ".join(conds)) if conds else ""), params

UPLOADS_DIR = os.environ.get("HSA_UPLOADS_DIR") or os.path.join(BASE_DIR, "uploads")
BACKUPS_DIR = os.environ.get("HSA_BACKUPS_DIR") or os.path.join(BASE_DIR, "backups")
TEMPLATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates", "index.html")

os.makedirs(UPLOADS_DIR, exist_ok=True)
os.makedirs(BACKUPS_DIR, exist_ok=True)

class HSAHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # Clean terminal logging
        print(f"[{datetime.now().strftime('%H:%M:%S')}] {self.command} {self.path} - {args[0]}")

    def send_security_headers(self, no_store: bool = False):
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'SAMEORIGIN')
        self.send_header('Referrer-Policy', 'strict-origin-when-cross-origin')
        if no_store:
            self.send_header('Cache-Control', 'no-store')

    def send_json(self, data, status: int = 200, cookie_headers: list = None):
        body = json.dumps(data, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_security_headers(no_store=True)
        if cookie_headers:
            for ch in cookie_headers:
                self.send_header('Set-Cookie', ch)
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, message: str, status: int = 400):
        self.send_json({"error": message, "success": False}, status=status)

    def get_auth_token(self) -> Optional[str]:
        # Check Authorization header: Bearer <token>
        auth_header = self.headers.get('Authorization', '')
        if auth_header.startswith('Bearer '):
            return auth_header[7:].strip()
        
        # Check Cookie: hsa_session=<token>
        cookie_header = self.headers.get('Cookie', '')
        for c in cookie_header.split(';'):
            c = c.strip()
            if c.startswith('hsa_session='):
                return c.split('=', 1)[1].strip()
        return None

    def get_current_user(self) -> Optional[dict]:
        token = self.get_auth_token()
        if not token:
            return None
        return get_session_user(token)

    def is_read_only_user(self) -> bool:
        user = self.get_current_user()
        return bool(user and user.get('role') == 'visualizacao')

    def client_ip(self) -> str:
        """IP real do cliente para auditoria e rate limit (sem proxy reverso,
        X-Forwarded-For não é confiável e deve ser ignorado)."""
        return self.client_address[0] if self.client_address else '127.0.0.1'

    def log_evento(self, user_id, user_name, action, details, **kwargs):
        """Auditoria best-effort para eventos de leitura/download: nunca bloqueia
        a resposta se o registro falhar. Mutações usam log_audit transacional."""
        kwargs.setdefault('ip', self.client_ip())
        try:
            log_audit(user_id, user_name, action, details, **kwargs)
        except Exception as e:
            print(f"[Auditoria] falha ao registrar {action}: {e}")

    def parse_body_json(self) -> dict:
        try:
            content_length = int(self.headers.get('Content-Length', 0))
        except (TypeError, ValueError):
            return {}
        if content_length <= 0 or content_length > MAX_JSON_BYTES:
            return {}
        raw = self.rfile.read(content_length)
        try:
            parsed = json.loads(raw.decode('utf-8'))
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header('Allow', 'GET, POST, PUT, DELETE, OPTIONS')
        self.send_security_headers()
        self.end_headers()

    # =========================================================================
    # GET ROUTES
    # =========================================================================
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        # 1. Main SPA Page & Login Page
        if path in ["/", "/index.html", "/login"]:
            if os.path.exists(TEMPLATE_PATH):
                with open(TEMPLATE_PATH, "rb") as f:
                    content = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.send_security_headers()
                self.end_headers()
                self.wfile.write(content)
            else:
                self.send_error_json("Template não encontrado", 404)
            return

        # 2. File Download / Preview (/uploads/<filename>) — exige login;
        # fornecedor só acessa os próprios documentos. Toda leitura é auditada.
        if path.startswith("/uploads/"):
            user = self.get_current_user()
            if not user:
                self.send_error_json("Faça login para acessar documentos.", 401)
                return
            fname = os.path.basename(urllib.parse.unquote(path[9:]))
            filepath = _safe_join(UPLOADS_DIR, fname)
            doc = None
            if filepath and os.path.exists(filepath) and os.path.isfile(filepath):
                conn = get_db_connection()
                cur = conn.cursor()
                cur.execute("SELECT id, supplier_id, title FROM documents WHERE file_path = ?", (fname,))
                row = cur.fetchone()
                conn.close()
                doc = dict(row) if row else None
                if user['role'] == 'fornecedor' and (not doc or doc['supplier_id'] != user['supplier_id']):
                    self.send_error_json("Acesso não autorizado a este documento.", 403)
                    return
                self.log_evento(user['id'], user['name'], "DOWNLOAD_DOCUMENTO",
                                f"Acessou o arquivo '{fname}'"
                                + (f" (documento '{doc['title']}', fornecedor ID {doc['supplier_id']})" if doc else " (sem registro de documento)"),
                                entity_type='document', entity_id=doc['id'] if doc else None,
                                metadata={"file_path": fname})
            if filepath and os.path.exists(filepath) and os.path.isfile(filepath):
                mime, _ = mimetypes.guess_type(filepath)
                if mime not in ("application/pdf", "image/jpeg", "image/png"):
                    mime = "application/octet-stream"
                size = os.path.getsize(filepath)
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(size))
                self.send_header("Content-Disposition", f"inline; filename*=UTF-8''{urllib.parse.quote(fname)}")
                self.send_security_headers(no_store=True)
                self.end_headers()
                with open(filepath, "rb") as f:
                    shutil_copy = f.read(65536)
                    while shutil_copy:
                        self.wfile.write(shutil_copy)
                        shutil_copy = f.read(65536)
            else:
                self.send_error_json("Arquivo não encontrado", 404)
            return

        # 3. Backup Download (/backups/<filename>)
        if path.startswith("/backups/"):
            user = self.get_current_user()
            if not user or user['role'] not in ['admin', 'compras', 'farmacia']:
                self.send_error_json("Acesso não autorizado.", 403)
                return
            fname = os.path.basename(urllib.parse.unquote(path[9:]))
            filepath = _safe_join(BACKUPS_DIR, fname)
            if filepath and os.path.exists(filepath) and os.path.isfile(filepath):
                conn = get_db_connection()
                cur = conn.cursor()
                cur.execute("SELECT id FROM backups WHERE filename = ?", (fname,))
                brow = cur.fetchone()
                conn.close()
                self.log_evento(user['id'], user['name'], "DOWNLOAD_BACKUP",
                                f"Download do backup '{fname}'.",
                                entity_type='backup', entity_id=brow['id'] if brow else None,
                                metadata={"filename": fname})
                size = os.path.getsize(filepath)
                safe_disp = re.sub(r'[^A-Za-z0-9._-]+', '_', fname)
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(size))
                self.send_header("Content-Disposition", f'attachment; filename="{safe_disp}"')
                self.send_security_headers(no_store=True)
                self.end_headers()
                with open(filepath, "rb") as f:
                    self.wfile.write(f.read())
            else:
                self.send_error_json("Arquivo de backup não encontrado", 404)
            return

        # 4. Check Current User Profile
        if path == "/api/auth/me":
            user = self.get_current_user()
            if not user:
                self.send_json({"authenticated": False, "user": None})
            else:
                self.send_json({"authenticated": True, "user": user})
            return

        # 5. Dashboard Metrics
        if path == "/api/dashboard/stats":
            user = self.get_current_user()
            if not user:
                self.send_error_json("Faça login para acessar o painel.", 401)
                return
            conn = get_db_connection()
            cur = conn.cursor()
            today = datetime.now().date()
            today_str = today.strftime("%Y-%m-%d")
            in_30_days_str = (today + timedelta(days=30)).strftime("%Y-%m-%d")

            is_forn = user['role'] == 'fornecedor'
            supp_filter_sql = " WHERE id = ?" if is_forn else ""
            supp_filter_params = (user['supplier_id'],) if is_forn else ()
            doc_filter_sql = " WHERE supplier_id = ?" if is_forn else ""
            doc_filter_params = (user['supplier_id'],) if is_forn else ()

            # Suppliers counts
            cur.execute(f"SELECT status, COUNT(*) as count FROM suppliers{supp_filter_sql} GROUP BY status", supp_filter_params)
            supp_counts = {row['status']: row['count'] for row in cur.fetchall()}
            total_supp = sum(supp_counts.values())

            # Documents counts
            cur.execute(f"SELECT COUNT(*) as count FROM documents{doc_filter_sql}", doc_filter_params)
            total_docs = cur.fetchone()['count']

            # Documents expired
            if is_forn:
                cur.execute("SELECT COUNT(*) as count FROM documents WHERE supplier_id = ? AND data_vencimento < ?",
                            (user['supplier_id'], today_str))
            else:
                cur.execute("SELECT COUNT(*) as count FROM documents WHERE data_vencimento < ?", (today_str,))
            expired_docs = cur.fetchone()['count']

            # Documents expiring in <= 30 days
            if is_forn:
                cur.execute("""
                    SELECT COUNT(*) as count FROM documents
                    WHERE supplier_id = ? AND data_vencimento >= ? AND data_vencimento <= ?
                """, (user['supplier_id'], today_str, in_30_days_str))
            else:
                cur.execute("""
                    SELECT COUNT(*) as count FROM documents 
                    WHERE data_vencimento >= ? AND data_vencimento <= ?
                """, (today_str, in_30_days_str))
            expiring_30_docs = cur.fetchone()['count']

            # Critical alerts list (top 8)
            if is_forn:
                cur.execute("""
                    SELECT 
                        d.id as doc_id, d.title, d.data_vencimento, d.doc_type_code, d.status_validacao,
                        s.id as supplier_id, s.razao_social, s.email, s.telefone, s.categoria
                    FROM documents d
                    JOIN suppliers s ON d.supplier_id = s.id
                    WHERE s.id = ? AND s.status != 'inativo' AND d.data_vencimento <= ?
                    ORDER BY d.data_vencimento ASC
                    LIMIT 8
                """, (user['supplier_id'], in_30_days_str))
            else:
                cur.execute("""
                    SELECT 
                        d.id as doc_id, d.title, d.data_vencimento, d.doc_type_code, d.status_validacao,
                        s.id as supplier_id, s.razao_social, s.email, s.telefone, s.categoria
                    FROM documents d
                    JOIN suppliers s ON d.supplier_id = s.id
                    WHERE s.status != 'inativo' AND d.data_vencimento <= ?
                    ORDER BY d.data_vencimento ASC
                    LIMIT 8
                """, (in_30_days_str,))
            critical_docs = []
            for row in cur.fetchall():
                v_date = datetime.strptime(row['data_vencimento'], "%Y-%m-%d").date()
                diff = (v_date - today).days
                critical_docs.append({
                    "doc_id": row['doc_id'],
                    "title": row['title'],
                    "data_vencimento": row['data_vencimento'],
                    "doc_type_code": row['doc_type_code'],
                    "supplier_id": row['supplier_id'],
                    "razao_social": row['razao_social'],
                    "email": row['email'],
                    "telefone": row['telefone'],
                    "categoria": row['categoria'],
                    "days_remaining": diff,
                    "is_expired": diff < 0
                })

            # Notifications count
            if is_forn:
                cur.execute("SELECT COUNT(*) as count FROM notifications_log WHERE supplier_id = ?", (user['supplier_id'],))
            else:
                cur.execute("SELECT COUNT(*) as count FROM notifications_log")
            total_notifications = cur.fetchone()['count']

            # Last CRON run
            cur.execute("SELECT last_cron_run FROM notification_settings LIMIT 1")
            row_st = cur.fetchone()
            last_cron = row_st['last_cron_run'] if row_st else None

            conn.close()

            self.send_json({
                "suppliers": {
                    "total": total_supp,
                    "regulares": supp_counts.get("regular", 0),
                    "irregulares": supp_counts.get("irregular", 0),
                    "pendentes": supp_counts.get("pendente", 0),
                    "inativos": supp_counts.get("inativo", 0)
                },
                "documents": {
                    "total": total_docs,
                    "vencidos": expired_docs,
                    "a_vencer_30": expiring_30_docs,
                    "regulares": total_docs - expired_docs - expiring_30_docs
                },
                "total_notifications": total_notifications,
                "last_cron_run": last_cron,
                "critical_alerts": critical_docs
            })
            return

        # 6. Suppliers List
        if path == "/api/suppliers":
            user = self.get_current_user()
            if not user:
                self.send_error_json("Faça login para listar fornecedores.", 401)
                return
            conn = get_db_connection()
            cur = conn.cursor()

            # If user is a supplier, return only their profile
            if user['role'] == 'fornecedor':
                cur.execute("SELECT * FROM suppliers WHERE id = ?", (user['supplier_id'],))
            else:
                search = query.get('search', [''])[0].strip()
                status_filter = query.get('status', [''])[0].strip()
                cat_filter = query.get('categoria', [''])[0].strip()

                sql = "SELECT * FROM suppliers WHERE 1=1"
                params = []

                if search:
                    sql += " AND (razao_social LIKE ? OR nome_fantasia LIKE ? OR cnpj LIKE ?)"
                    params.extend([f"%{search}%", f"%{search}%", f"%{search}%"])
                if status_filter:
                    sql += " AND status = ?"
                    params.append(status_filter)
                if cat_filter:
                    sql += " AND categoria LIKE ?"
                    params.append(f"%{cat_filter}%")

                sql += " ORDER BY razao_social ASC"
                cur.execute(sql, params)

            suppliers = [dict(r) for r in cur.fetchall()]

            # Attach document counts for each supplier
            today_str = datetime.now().date().strftime("%Y-%m-%d")
            for s in suppliers:
                cur.execute("""
                    SELECT 
                        COUNT(*) as total,
                        SUM(CASE WHEN data_vencimento < ? THEN 1 ELSE 0 END) as vencidos
                    FROM documents WHERE supplier_id = ?
                """, (today_str, s['id']))
                dinfo = cur.fetchone()
                s['total_docs'] = dinfo['total'] or 0
                s['vencidos_docs'] = dinfo['vencidos'] or 0

            conn.close()
            self.send_json(suppliers)
            return

        # 6b. PDF único com toda a documentação do fornecedor
        if path.startswith("/api/suppliers/") and path.endswith("/pdf"):
            user = self.get_current_user()
            supp_id_str = path.split("/")[3]
            if not user or not supp_id_str.isdigit() or (
                    user['role'] == 'fornecedor' and user['supplier_id'] != int(supp_id_str)):
                self.send_error_json("Acesso não autorizado.", 403)
                return

            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("SELECT * FROM suppliers WHERE id = ?", (int(supp_id_str),))
            supp = cur.fetchone()
            cur.execute("""
                SELECT d.*, dt.name as doc_type_name
                FROM documents d
                LEFT JOIN document_types dt ON d.doc_type_code = dt.code
                WHERE d.supplier_id = ?
                ORDER BY dt.name ASC, d.data_vencimento DESC
            """, (int(supp_id_str),))
            docs = [dict(d) for d in cur.fetchall()]
            conn.close()

            if not supp or not docs:
                self.send_error_json("Fornecedor sem documentos anexados.", 404)
                return

            from app.dossie_pdf import gerar_dossie
            pdf = gerar_dossie(dict(supp), docs, UPLOADS_DIR)
            self.log_evento(user['id'], user['name'], "EXPORTACAO_DOSSIER_FORNECEDOR",
                            f"Exportou o dossiê PDF do fornecedor '{supp['razao_social']}' (ID {supp_id_str}, {len(docs)} documento(s)).",
                            entity_type='supplier', entity_id=int(supp_id_str),
                            metadata={"documentos": len(docs)})
            nome = "".join(c for c in supp['cnpj'] if c.isdigit()) or supp_id_str
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(len(pdf)))
            self.send_header("Content-Disposition", f'inline; filename="documentos_{nome}.pdf"')
            self.send_security_headers(no_store=True)
            self.end_headers()
            self.wfile.write(pdf)
            return


        # 7. Single Supplier Details
        if path.startswith("/api/suppliers/"):
            supp_id_str = path[len("/api/suppliers/"):]
            if supp_id_str.isdigit():
                supp_id = int(supp_id_str)
                user = self.get_current_user()
                if not user:
                    self.send_error_json("Faça login para acessar os dados do fornecedor.", 401)
                    return
                if user['role'] == 'fornecedor' and user['supplier_id'] != supp_id:
                    self.send_error_json("Acesso não autorizado aos dados de outro fornecedor.", 403)
                    return

                conn = get_db_connection()
                cur = conn.cursor()
                cur.execute("SELECT * FROM suppliers WHERE id = ?", (supp_id,))
                supp = cur.fetchone()
                if not supp:
                    conn.close()
                    self.send_error_json("Fornecedor não encontrado", 404)
                    return

                supplier_dict = dict(supp)

                # Get documents for this supplier
                cur.execute("""
                    SELECT 
                        d.*, dt.name as doc_type_name, dt.is_mandatory, dt.description as doc_type_desc
                    FROM documents d
                    LEFT JOIN document_types dt ON d.doc_type_code = dt.code
                    WHERE d.supplier_id = ?
                    ORDER BY d.data_vencimento ASC
                """, (supp_id,))
                docs = [dict(d) for d in cur.fetchall()]
                
                # Add status indicators
                today = datetime.now().date()
                for doc in docs:
                    v_date = datetime.strptime(doc['data_vencimento'], "%Y-%m-%d").date()
                    diff = (v_date - today).days
                    doc['days_remaining'] = diff
                    doc['is_expired'] = diff < 0
                    doc['is_warning'] = 0 <= diff <= 30

                supplier_dict['documents'] = docs
                conn.close()
                self.send_json(supplier_dict)
                return

        # 8. Document Types List
        if path == "/api/document-types":
            user = self.get_current_user()
            if not user:
                self.send_error_json("Faça login para acessar os tipos de documentos.", 401)
                return
            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("SELECT * FROM document_types ORDER BY is_mandatory DESC, name ASC")
            types = [dict(r) for r in cur.fetchall()]
            conn.close()
            self.send_json(types)
            return

        # 9. Documents List (Across Hospital or Supplier)
        if path == "/api/documents":
            user = self.get_current_user()
            if not user:
                self.send_error_json("Faça login para listar documentos.", 401)
                return
            conn = get_db_connection()
            cur = conn.cursor()

            sql = """
                SELECT 
                    d.*, dt.name as doc_type_name,
                    s.razao_social, s.cnpj, s.categoria,
                    uu.name AS uploaded_by_name, vu.name AS validated_by_name
                FROM documents d
                JOIN suppliers s ON d.supplier_id = s.id
                JOIN document_types dt ON d.doc_type_code = dt.code
                LEFT JOIN users uu ON d.uploaded_by_user_id = uu.id
                LEFT JOIN users vu ON d.validated_by_user_id = vu.id
                WHERE 1=1
            """
            params = []
            if user['role'] == 'fornecedor':
                sql += " AND d.supplier_id = ?"
                params.append(user['supplier_id'])
            
            supp_filter = query.get('supplier_id', [''])[0]
            if supp_filter.isdigit():
                sql += " AND d.supplier_id = ?"
                params.append(int(supp_filter))

            sql += " ORDER BY d.data_vencimento ASC"
            cur.execute(sql, params)
            docs = [dict(r) for r in cur.fetchall()]

            today = datetime.now().date()
            for doc in docs:
                v_date = datetime.strptime(doc['data_vencimento'], "%Y-%m-%d").date()
                diff = (v_date - today).days
                doc['days_remaining'] = diff
                doc['is_expired'] = diff < 0
                doc['is_warning'] = 0 <= diff <= 30

            conn.close()
            self.send_json(docs)
            return

        # 10. Notifications Log History
        if path == "/api/notifications":
            user = self.get_current_user()
            if not user:
                self.send_error_json("Faça login para acessar notificações.", 401)
                return
            conn = get_db_connection()
            cur = conn.cursor()

            sql = """
                SELECT 
                    n.*, s.razao_social, d.title as doc_title
                FROM notifications_log n
                LEFT JOIN suppliers s ON n.supplier_id = s.id
                LEFT JOIN documents d ON n.document_id = d.id
                WHERE 1=1
            """
            params = []
            if user['role'] == 'fornecedor':
                sql += " AND n.supplier_id = ?"
                params.append(user['supplier_id'])

            sql += " ORDER BY n.sent_at DESC LIMIT 100"
            cur.execute(sql, params)
            logs = [dict(r) for r in cur.fetchall()]
            conn.close()
            self.send_json(logs)
            return

        # 11. Notification Settings
        if path == "/api/notifications/settings":
            user = self.get_current_user()
            if not user or user['role'] != 'admin':
                self.send_error_json("Acesso não autorizado.", 403)
                return

            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("SELECT * FROM notification_settings LIMIT 1")
            row = cur.fetchone()
            conn.close()
            dados = dict(row) if row else {}
            dados['smtp_password_set'] = bool(dados.get('smtp_password'))
            dados.pop('smtp_password', None)   # nunca devolve a senha
            self.send_json(dados)
            return

        # 12. Audit Logs (somente leitura; limpeza/retenção roda no CRON)
        if path == "/api/audit-logs":
            user = self.get_current_user()
            if not user or user['role'] != 'admin':
                self.send_error_json("Acesso não autorizado.", 403)
                return

            def _int_param(nome, padrao):
                try:
                    return int(query.get(nome, [str(padrao)])[0])
                except (TypeError, ValueError):
                    return padrao

            page = max(1, _int_param('page', 1))
            per_page = min(200, max(1, _int_param('per_page', 50)))
            where, params = montar_filtro_auditoria(query)

            conn = get_db_connection()
            cur = conn.cursor()
            total = cur.execute(f"SELECT COUNT(*) AS n FROM audit_logs{where}", params).fetchone()['n']
            cur.execute(f"""
                SELECT * FROM audit_logs{where}
                ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?
            """, (*params, per_page, (page - 1) * per_page))
            items = []
            for r in cur.fetchall():
                item = dict(r)
                if item.get('metadata'):
                    try:
                        item['metadata'] = json.loads(item['metadata'])
                    except (ValueError, TypeError):
                        pass
                items.append(item)
            actions = [r['action'] for r in cur.execute(
                "SELECT DISTINCT action FROM audit_logs ORDER BY action").fetchall()]
            categories = [r['category'] for r in cur.execute(
                "SELECT DISTINCT category FROM audit_logs WHERE category IS NOT NULL ORDER BY category").fetchall()]
            users = [{"id": r['user_id'], "name": r['user_name']} for r in cur.execute("""
                SELECT user_id, MAX(user_name) AS user_name FROM audit_logs
                WHERE user_id IS NOT NULL GROUP BY user_id ORDER BY user_name
            """).fetchall()]
            conn.close()
            self.send_json({
                "items": items, "total": total, "page": page, "per_page": per_page,
                "pages": max(1, -(-total // per_page)), "actions": actions,
                "categories": categories, "users": users,
            })
            return

        # 12b. Exportar Auditoria (CSV, mesmos filtros da listagem) — somente admin
        if path == "/api/audit-logs/export":
            user = self.get_current_user()
            if not user or user['role'] != 'admin':
                self.send_error_json("Acesso não autorizado.", 403)
                return

            where, params = montar_filtro_auditoria(query)
            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute(f"""
                SELECT * FROM audit_logs{where}
                ORDER BY created_at DESC, id DESC LIMIT 10000
            """, params)
            rows = [dict(r) for r in cur.fetchall()]
            conn.close()

            self.log_evento(user['id'], user['name'], "EXPORTACAO_AUDITORIA_CSV",
                            f"Exportou a auditoria em CSV ({len(rows)} registro(s) com os filtros aplicados).",
                            metadata={"registros": len(rows),
                                      "filtros": {k: query.get(k, [''])[0] for k in
                                                  ('action', 'category', 'user_id', 'q', 'from', 'to', 'include_system')
                                                  if query.get(k, [''])[0]}})

            output = io.StringIO()
            writer = csv.writer(output, delimiter=';')
            writer.writerow(["Data/Hora", "Usuário", "ID Usuário", "Ação", "Categoria",
                             "Entidade", "ID Entidade", "Detalhes", "Metadados", "IP"])
            for r in rows:
                writer.writerow([_sanitize_csv_cell(v) for v in [
                    r['created_at'], r['user_name'] or '', r['user_id'] or '',
                    r['action'], r.get('category') or '', r.get('entity_type') or '',
                    r.get('entity_id') or '', r['details'],
                    r['metadata'] if isinstance(r.get('metadata'), str) else json.dumps(r.get('metadata'), ensure_ascii=False, default=str) if r.get('metadata') else '',
                    r['ip_address'] or '']])
            csv_data = output.getvalue().encode('utf-8-sig')
            nome_arquivo = f"auditoria_hsa_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Length", str(len(csv_data)))
            self.send_header("Content-Disposition", f'attachment; filename="{nome_arquivo}"')
            self.send_security_headers(no_store=True)
            self.end_headers()
            self.wfile.write(csv_data)
            return

        # 13. Backups List
        if path == "/api/backups":
            user = self.get_current_user()
            if not user or user['role'] not in ['admin', 'compras', 'farmacia']:
                self.send_error_json("Acesso não autorizado.", 403)
                return

            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("SELECT * FROM backups ORDER BY created_at DESC, id DESC")
            disponiveis = []
            vistos = set()
            orfaos = []
            for r in cur.fetchall():
                b = dict(r)
                caminho = os.path.join(BACKUPS_DIR, b['filename'])
                if os.path.isfile(caminho) and b['filename'] not in vistos:
                    vistos.add(b['filename'])
                    disponiveis.append(b)
                else:
                    orfaos.append(b['id'])   # sem arquivo na pasta, ou nome repetido

            # Limpa do registro as linhas que não têm arquivo de verdade
            for oid in orfaos:
                cur.execute("DELETE FROM backups WHERE id = ?", (oid,))
            conn.commit()
            conn.close()
            self.send_json(disponiveis[:50])
            return

        # 14. Export Suppliers CSV
        if path == "/api/export/suppliers-csv":
            user = self.get_current_user()
            if not user or user['role'] not in ['admin', 'compras', 'farmacia']:
                self.send_error_json("Acesso não autorizado.", 403)
                return

            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("""
                SELECT 
                    id, razao_social, nome_fantasia, cnpj, inscricao_estadual,
                    email, telefone, contato_responsavel, categoria, status,
                    cidade, uf, created_at
                FROM suppliers
                ORDER BY razao_social ASC
            """)
            rows = cur.fetchall()
            conn.close()

            self.log_evento(user['id'], user['name'], "EXPORTACAO_FORNECEDORES_CSV",
                            f"Exportou a lista de fornecedores em CSV ({len(rows)} registro(s)).",
                            metadata={"registros": len(rows)})
            output = io.StringIO()
            writer = csv.writer(output, delimiter=';')
            writer.writerow([
                "ID", "Razao Social", "Nome Fantasia", "CNPJ", "Inscricao Estadual",
                "Email", "Telefone", "Responsavel", "Categoria", "Status",
                "Cidade", "UF", "Data Cadastro"
            ])
            for r in rows:
                writer.writerow([_sanitize_csv_cell(r[c]) for c in r.keys()])
            
            csv_data = output.getvalue().encode('utf-8-sig')
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Length", str(len(csv_data)))
            self.send_header("Content-Disposition", 'attachment; filename="fornecedores_hsa_relatorio.csv"')
            self.send_security_headers(no_store=True)
            self.end_headers()
            self.wfile.write(csv_data)
            return

        # 14b. Export Suppliers PDF
        if path == "/api/export/suppliers-pdf":
            user = self.get_current_user()
            if not user or user['role'] not in ['admin', 'compras', 'farmacia']:
                self.send_error_json("Acesso não autorizado.", 403)
                return

            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("""
                SELECT razao_social, nome_fantasia, cnpj, email, telefone,
                       contato_responsavel, categoria, status
                FROM suppliers
                ORDER BY razao_social ASC
            """)
            rows = cur.fetchall()
            conn.close()

            try:
                from app.relatorios import gerar_pdf_fornecedores
                pdf_data = gerar_pdf_fornecedores(rows, user['name'])
            except ImportError:
                self.send_error_json("Biblioteca do PDF não instalada. No CMD, rode: pip install reportlab", 500)
                return

            self.log_evento(user['id'], user['name'], "EXPORTACAO_FORNECEDORES_PDF",
                            f"Exportou a lista de fornecedores em PDF ({len(rows)} registro(s)).",
                            metadata={"registros": len(rows)})
            nome_arquivo = f"fornecedores_hsa_relatorio_{datetime.now().strftime('%Y%m%d')}.pdf"
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(len(pdf_data)))
            self.send_header("Content-Disposition", f'inline; filename="{nome_arquivo}"')
            self.send_security_headers(no_store=True)
            self.end_headers()
            self.wfile.write(pdf_data)
            return

        # 15. Users List
        if path == "/api/users":
            user = self.get_current_user()
            if not user or user['role'] not in ['admin', 'compras', 'farmacia']:
                self.send_error_json("Acesso não autorizado.", 403)
                return

            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("""
                SELECT u.id, u.name, u.email, u.role, u.supplier_id, u.active, u.created_at,
                       s.razao_social as supplier_name
                FROM users u
                LEFT JOIN suppliers s ON u.supplier_id = s.id
                ORDER BY u.role ASC, u.name ASC
            """)
            users = [dict(r) for r in cur.fetchall()]
            conn.close()
            self.send_json(users)
            return

        self.send_error_json("Endpoint não encontrado", 404)

    # =========================================================================
    # POST & PUT ROUTES
    # =========================================================================
    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        # 1. Login
        if path == "/api/auth/login":
            data = self.parse_body_json()
            email_addr = str(data.get('email', '')).strip()
            pwd = str(data.get('password', ''))
            ip = self.client_ip()

            if _login_rate_limited(ip, email_addr):
                self.log_evento(None, email_addr or 'desconhecido', "LOGIN_FALHA",
                                f"Tentativas excessivas de login bloqueadas temporariamente para '{email_addr or '—'}'.",
                                entity_type='user', metadata={"email": email_addr, "motivo": "rate_limit"})
                self.send_error_json("Muitas tentativas de login. Aguarde alguns minutos e tente novamente.", 429)
                return

            user = authenticate_user(email_addr, pwd)
            if not user:
                _record_login_failure(ip, email_addr)
                tentativa = email_addr
                self.log_evento(None, tentativa or 'desconhecido', "LOGIN_FALHA",
                                f"Tentativa de login falhou para '{tentativa or '—'}' (credenciais inválidas ou usuário inativo).",
                                entity_type='user', metadata={"email": tentativa})
                self.send_error_json("Credenciais inválidas ou usuário inativo.", 401)
                return

            _clear_login_failures(ip, email_addr)
            token = create_session(user)
            log_audit(user['id'], user['name'], "LOGIN", f"Usuário realizou login com perfil [{user['role']}].",
                      ip=ip, entity_type='user', entity_id=user['id'],
                      metadata={"role": user['role']})

            cookie = f"hsa_session={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={86400 * 7}"
            self.send_json({
                "success": True,
                "token": token,
                "user": user,
                "message": f"Bem-vindo(a), {user['name']}!"
            }, cookie_headers=[cookie])
            return

        # Perfil somente leitura: bloqueia qualquer ação de escrita
        if path not in ('/api/auth/logout', '/api/auth/change-password', '/api/export/documents-pdf') and self.is_read_only_user():
            self.send_error_json("Perfil de visualização: ação não permitida.", 403)
            return

        # 2. Logout
        if path == "/api/auth/logout":
            token = self.get_auth_token()
            user = self.get_current_user()
            if user:
                log_audit(user['id'], user['name'], "LOGOUT", "Sessão encerrada pelo usuário.",
                          ip=self.client_ip(), entity_type='user', entity_id=user['id'])
            if token:
                destroy_session(token)
            
            cookie = "hsa_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
            self.send_json({"success": True}, cookie_headers=[cookie])
            return

        # 2b. Alterar a própria senha
        if path == "/api/auth/change-password":
            user = self.get_current_user()
            if not user:
                self.send_error_json("Sessão expirada. Faça login novamente.", 401)
                return
            data = self.parse_body_json()
            atual = data.get('current_password', '')
            nova = data.get('new_password', '')

            if not authenticate_user(user['email'], atual):
                self.send_error_json("A senha atual está incorreta.")
                return
            if len(nova) < 8:
                self.send_error_json("A nova senha deve ter pelo menos 8 caracteres.")
                return
            if not any(c.isalpha() for c in nova) or not any(c.isdigit() for c in nova):
                self.send_error_json("A nova senha deve conter letras e números.")
                return
            if nova == atual:
                self.send_error_json("A nova senha deve ser diferente da atual.")
                return

            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("UPDATE users SET password_hash = ?, must_change_password = 0 WHERE id = ?",
                        (hash_password(nova), user['id']))
            log_audit(user['id'], user['name'], "ALTERAR_SENHA", "Usuário alterou a própria senha.",
                      ip=self.client_ip(), conn=conn, entity_type='user', entity_id=user['id'])
            conn.commit()
            conn.close()

            user['must_change_password'] = 0   # atualiza a sessão em uso
            destroy_user_sessions(user['id'], keep_token=self.get_auth_token())
            self.send_json({"success": True, "message": "Senha alterada com sucesso."})
            return

                    # 14c. Relatório PDF do Repositório de Documentos (respeita os filtros da tela)
        if path == "/api/export/documents-pdf":
            user = self.get_current_user()
            if not user:
                self.send_error_json("Sessão expirada. Faça login novamente.", 401)
                return

            data = self.parse_body_json()
            ids = [int(i) for i in data.get('ids', []) if str(i).isdigit()]
            filtros = [str(f)[:200] for f in data.get('filtros', [])][:20]
            if not ids:
                self.send_error_json("Nenhum documento para o relatório.")
                return

            conn = get_db_connection()
            cur = conn.cursor()
            por_id = {}
            for i in range(0, len(ids), 500):
                bloco = ids[i:i + 500]
                sql = f"""
                    SELECT d.id, d.title, d.data_emissao, d.data_vencimento, d.status_validacao,
                           dt.name AS doc_type_name, s.razao_social, s.cnpj
                    FROM documents d
                    JOIN suppliers s ON d.supplier_id = s.id
                    JOIN document_types dt ON d.doc_type_code = dt.code
                    WHERE d.id IN ({",".join("?" * len(bloco))})
                """
                params = list(bloco)
                if user['role'] == 'fornecedor':
                    sql += " AND d.supplier_id = ?"
                    params.append(user['supplier_id'])
                cur.execute(sql, params)
                for r in cur.fetchall():
                    por_id[r['id']] = r
            conn.close()

            rows = [por_id[i] for i in ids if i in por_id]   # mantém a ordem da tela

            try:
                from app.relatorios import gerar_pdf_documentos
                pdf_data = gerar_pdf_documentos(rows, filtros, user['name'])
            except ImportError:
                self.send_error_json("Biblioteca do PDF não instalada. No CMD, rode: pip install reportlab", 500)
                return

            self.log_evento(user['id'], user['name'], "EXPORTACAO_DOCUMENTOS_PDF",
                            f"Exportou o relatório PDF do repositório de documentos ({len(rows)} documento(s)).",
                            metadata={"documentos": len(rows)})
            nome_arquivo = f"repositorio_documentos_hsa_{datetime.now().strftime('%Y%m%d')}.pdf"
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(len(pdf_data)))
            self.send_header("Content-Disposition", f'inline; filename="{nome_arquivo}"')
            self.send_security_headers(no_store=True)
            self.end_headers()
            self.wfile.write(pdf_data)
            return

        # 3. Public Pre-Cadastro (Supplier Self-Registration)
        if path == "/api/auth/pre-cadastro":
            # Auto-cadastro público desativado: cadastros só pela equipe do hospital.
            self.send_error_json("Pré-cadastro online desativado. Procure o Setor de Compras do hospital.", 403)
            return

        if False:  # código antigo do pré-cadastro, mantido sem uso
            data = self.parse_body_json()
            razao = data.get('razao_social', '').strip()
            cnpj = data.get('cnpj', '').strip()
            email_addr = data.get('email', '').strip()
            senha = data.get('senha', '').strip()
            categoria = data.get('categoria', 'Materiais Médico-Hospitalares').strip()

            if not razao or not cnpj or not email_addr or not senha:
                self.send_error_json("Campos obrigatórios: Razão Social, CNPJ, E-mail e Senha.")
                return

            conn = get_db_connection()
            cur = conn.cursor()
            
            # Check unique CNPJ and Email
            cur.execute("SELECT id FROM suppliers WHERE cnpj = ?", (cnpj,))
            if cur.fetchone():
                conn.close()
                self.send_error_json("Este CNPJ já possui cadastro no sistema.")
                return
            
            cur.execute("SELECT id FROM users WHERE LOWER(email) = LOWER(?)", (email_addr,))
            if cur.fetchone():
                conn.close()
                self.send_error_json("Este e-mail já está em uso por outro usuário.")
                return

            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            cur.execute("""
                INSERT INTO suppliers (
                    razao_social, nome_fantasia, cnpj, inscricao_estadual,
                    email, telefone, contato_responsavel, categoria,
                    endereco, cidade, uf, cep, status, observacoes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pendente', ?, ?, ?)
            """, (
                razao, data.get('nome_fantasia', razao), cnpj, data.get('inscricao_estadual', ''),
                email_addr, data.get('telefone', ''), data.get('contato_responsavel', ''),
                categoria, data.get('endereco', ''), data.get('cidade', 'Curvelo'), data.get('uf', 'MG'),
                data.get('cep', ''), "Pré-cadastro realizado online pelo próprio fornecedor.", now, now
            ))
            supp_id = cur.lastrowid

            # Create User Account for the Supplier
            pwd_hash = hash_password(senha)
            cur.execute("""
                INSERT INTO users (name, email, password_hash, role, supplier_id, active, created_at)
                VALUES (?, ?, ?, 'fornecedor', ?, 1, ?)
            """, (razao, email_addr, pwd_hash, supp_id, now))
            new_user_id = cur.lastrowid

            log_audit(new_user_id, razao, "PRE_CADASTRO", f"Fornecedor efetuou auto-cadastro online (CNPJ: {cnpj}).",
                      ip=self.client_ip(), conn=conn, entity_type='supplier', entity_id=supp_id,
                      metadata={"cnpj": cnpj, "user_id": new_user_id})
            conn.commit()
            conn.close()

            user_obj = {
                "id": new_user_id,
                "name": razao,
                "email": email_addr,
                "role": "fornecedor",
                "supplier_id": supp_id
            }
            token = create_session(user_obj)
            cookie = f"hsa_session={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={86400 * 7}"
            self.send_json({
                "success": True,
                "message": "Pré-cadastro efetuado com sucesso! Agora você já pode enviar a documentação comprobatória.",
                "token": token,
                "user": user_obj
            }, cookie_headers=[cookie])
            return

        # 4. Create Supplier (By Hospital Staff)
        if path == "/api/suppliers":
            user = self.get_current_user()
            if not user or user['role'] not in ['admin', 'compras', 'farmacia']:
                self.send_error_json("Acesso não autorizado.", 403)
                return

            data = self.parse_body_json()
            razao = data.get('razao_social', '').strip()
            cnpj = data.get('cnpj', '').strip()
            email_addr = data.get('email', '').strip()
            categoria = data.get('categoria', 'Materiais Médico-Hospitalares').strip()

            if not razao or not cnpj or not email_addr:
                self.send_error_json("Razão Social, CNPJ e E-mail são obrigatórios.")
                return

            conn = get_db_connection()
            cur = conn.cursor()

            cur.execute("SELECT id FROM suppliers WHERE cnpj = ?", (cnpj,))
            if cur.fetchone():
                conn.close()
                self.send_error_json("CNPJ já cadastrado no sistema.")
                return

            cur.execute("SELECT id FROM users WHERE LOWER(email) = LOWER(?)", (email_addr,))
            if cur.fetchone():
                conn.close()
                self.send_error_json("Este e-mail comercial já está em uso por outro usuário/fornecedor.")
                return

            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            try:
                cur.execute("""
                    INSERT INTO suppliers (
                        razao_social, nome_fantasia, cnpj, inscricao_estadual,
                        email, telefone, contato_responsavel, categoria,
                        endereco, cidade, uf, cep, status, observacoes, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    razao, data.get('nome_fantasia', razao), cnpj, data.get('inscricao_estadual', ''),
                    email_addr, data.get('telefone', ''), data.get('contato_responsavel', ''),
                    categoria, data.get('endereco', ''), data.get('cidade', 'Curvelo'),
                    data.get('uf', 'MG'), data.get('cep', ''), data.get('status', 'regular'),
                    data.get('observacoes', ''), now, now
                ))
                supp_id = cur.lastrowid
                recalcular_status_fornecedor(cur, supp_id)
                log_audit(user['id'], user['name'], "CRIAR_FORNECEDOR", f"Cadastro do fornecedor {razao} (CNPJ: {cnpj}).",
                          ip=self.client_ip(), conn=conn, entity_type='supplier', entity_id=supp_id,
                          metadata={"razao_social": razao, "cnpj": cnpj, "categoria": categoria})
                conn.commit()
                conn.close()

                self.send_json({"success": True, "supplier_id": supp_id})
            except Exception as e:
                conn.close()
                self.send_error_json(f"Erro no banco de dados ao salvar fornecedor: {str(e)}")
            return

        # 5. Update Supplier Status (Active / Inactive / Regular / Irregular)
        if path.endswith("/status") and path.startswith("/api/suppliers/"):
            parts = path.split("/")
            if len(parts) < 4 or not parts[3].isdigit():
                self.send_error_json("Fornecedor inválido.", 400)
                return
            supp_id = int(parts[3])
            user = self.get_current_user()
            if not user or user['role'] not in ['admin', 'compras', 'farmacia']:
                self.send_error_json("Acesso não autorizado.", 403)
                return

            data = self.parse_body_json()
            new_status = data.get('status', 'regular')
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("SELECT status FROM suppliers WHERE id = ?", (supp_id,))
            _row_ant = cur.fetchone()
            status_anterior = _row_ant['status'] if _row_ant else None
            if new_status == 'ativar':
                # Reativa o fornecedor e recalcula a situação conforme a documentação:
                # documento(s) vencido(s) -> 'irregular'; nenhum vencido -> 'regular'.
                cur.execute("UPDATE suppliers SET status = 'regular', updated_at = ? WHERE id = ?", (now, supp_id))
                recalcular_status_fornecedor(cur, supp_id)
                cur.execute("SELECT status FROM suppliers WHERE id = ?", (supp_id,))
                row_status = cur.fetchone()
                final_status = row_status['status'] if row_status else 'regular'
                log_audit(user['id'], user['name'], "ALTERAR_STATUS_FORNECEDOR", f"Fornecedor ID {supp_id} reativado; situação recalculada para [{final_status}].",
                          ip=self.client_ip(), conn=conn, entity_type='supplier', entity_id=supp_id,
                          metadata={"de": status_anterior, "para": final_status, "acao": "ativar"})
                conn.commit()
                conn.close()

                self.send_json({"success": True, "new_status": final_status})
                return
            if new_status == 'regular':
                hoje = datetime.now().strftime("%Y-%m-%d")
                cur.execute("SELECT COUNT(*) AS n FROM documents WHERE supplier_id = ? AND data_vencimento < ?",
                            (supp_id, hoje))
                if cur.fetchone()['n'] > 0:
                    conn.close()
                    self.send_error_json("Este fornecedor tem documento(s) vencido(s). Atualize os documentos antes de marcá-lo como Regular.")
                    return
            cur.execute("UPDATE suppliers SET status = ?, updated_at = ? WHERE id = ?", (new_status, now, supp_id))
            log_audit(user['id'], user['name'], "ALTERAR_STATUS_FORNECEDOR", f"Fornecedor ID {supp_id} alterado para [{new_status}].",
                      ip=self.client_ip(), conn=conn, entity_type='supplier', entity_id=supp_id,
                      metadata={"de": status_anterior, "para": new_status})
            conn.commit()
            conn.close()

            self.send_json({"success": True, "new_status": new_status})
            return

        # 6. Upload Document (Multipart/Form-Data)
        if path == "/api/documents/upload":
            user = self.get_current_user()
            if not user:
                self.send_error_json("Faça login para anexar documentos.", 401)
                return

            ctype = self.headers.get('Content-Type', '')
            if not ctype.startswith('multipart/form-data'):
                self.send_error_json("O cabeçalho Content-Type deve ser multipart/form-data.")
                return

            try:
                content_length = int(self.headers.get('Content-Length', 0))
            except (TypeError, ValueError):
                self.send_error_json("Cabeçalho Content-Length inválido.", 400)
                return
            if content_length <= 0 or content_length > MAX_UPLOAD_BYTES:
                self.send_error_json("Tamanho de arquivo inválido ou acima do limite permitido (20 MB).", 413)
                return
            raw_body = self.rfile.read(content_length)

            # Parse multipart via email message parser
            msg = email.message_from_bytes(f'Content-Type: {ctype}\r\n\r\n'.encode('latin1') + raw_body)

            fields = {}
            file_data = None
            filename = None
            file_mime = None

            for part in msg.get_payload():
                name = part.get_param('name', header='content-disposition')
                fname = part.get_filename()
                payload = part.get_payload(decode=True)

                if fname:
                    filename = fname
                    file_data = payload
                    file_mime = part.get_content_type()
                else:
                    fields[name] = payload.decode('utf-8') if payload else ''

            supp_id_str = fields.get('supplier_id')
            doc_type_code = fields.get('doc_type_code', '').strip()
            title = fields.get('title', '').strip()
            data_emissao = fields.get('data_emissao', '').strip()
            data_vencimento = fields.get('data_vencimento', '').strip()

            if not supp_id_str or not supp_id_str.isdigit() or not doc_type_code or not title or not data_emissao or not data_vencimento:
                self.send_error_json("Campos obrigatórios faltando: fornecedor, tipo, título, data de emissão e vencimento.")
                return

            supp_id = int(supp_id_str)
            if user['role'] == 'fornecedor' and user['supplier_id'] != supp_id:
                self.send_error_json("Acesso não autorizado para outro fornecedor.", 403)
                return

            if not file_data or not filename:
                self.send_error_json("Arquivo comprobatório (PDF, JPG, PNG) não foi anexado.")
                return

            # Validate extension and file signature (magic bytes)
            clean_name = _sanitize_upload_filename(filename)
            ext = os.path.splitext(clean_name)[1].lower()
            if ext not in ['.pdf', '.jpg', '.jpeg', '.png']:
                self.send_error_json("Formato inválido. Apenas arquivos PDF, JPG e PNG são permitidos.")
                return
            if not _validate_file_magic(file_data, ext):
                self.send_error_json("Conteúdo do arquivo não corresponde à extensão permitida (PDF, JPG ou PNG).")
                return

            # Save file safely with timestamp prefix
            safe_filename = f"{supp_id}_{int(datetime.now().timestamp())}_{clean_name}"
            file_save_path = _safe_join(UPLOADS_DIR, safe_filename)
            if not file_save_path:
                self.send_error_json("Nome de arquivo inválido.", 400)
                return
            with open(file_save_path, "wb") as f:
                f.write(file_data)

            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            conn = get_db_connection()
            cur = conn.cursor()

            status_val = 'em_analise'

            cur.execute("""
                INSERT INTO documents (
                    supplier_id, doc_type_code, title, file_path, file_name, file_size, mime_type,
                    data_emissao, data_vencimento, status_validacao, uploaded_by_user_id,
                    validated_by_user_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                supp_id, doc_type_code, title, safe_filename, filename, len(file_data), file_mime or "application/octet-stream",
                data_emissao, data_vencimento, status_val, user['id'],
                None, now, now
            ))
            doc_id = cur.lastrowid
            recalcular_status_fornecedor(cur, supp_id)

            log_audit(user['id'], user['name'], "UPLOAD_DOCUMENTO",
                      f"Upload do documento '{title}' para o fornecedor ID {supp_id}. Vencimento: {data_vencimento}.",
                      ip=self.client_ip(), conn=conn, entity_type='document', entity_id=doc_id,
                      metadata={"title": title, "supplier_id": supp_id, "doc_type_code": doc_type_code,
                                "data_vencimento": data_vencimento, "file_name": filename})
            conn.commit()
            conn.close()

            self.send_json({
                "success": True,
                "message": "Documento anexado com sucesso!",
                "document_id": doc_id,
                "filename": filename
            })
            return

        # 6b. Substituir o arquivo de um documento já cadastrado
        if path.startswith("/api/documents/") and path.endswith("/replace"):
            user = self.get_current_user()
            if not user:
                self.send_error_json("Faça login para substituir documentos.", 401)
                return

            doc_id_str = path.split("/")[3]
            if not doc_id_str.isdigit():
                self.send_error_json("Documento inválido.", 400)
                return
            doc_id = int(doc_id_str)
            ctype = self.headers.get('Content-Type', '')
            if not ctype.startswith('multipart/form-data'):
                self.send_error_json("O cabeçalho Content-Type deve ser multipart/form-data.")
                return

            try:
                content_length = int(self.headers.get('Content-Length', 0))
            except (TypeError, ValueError):
                self.send_error_json("Cabeçalho Content-Length inválido.", 400)
                return
            if content_length <= 0 or content_length > MAX_UPLOAD_BYTES:
                self.send_error_json("Tamanho de arquivo inválido ou acima do limite permitido (20 MB).", 413)
                return
            raw_body = self.rfile.read(content_length)
            msg = email.message_from_bytes(f'Content-Type: {ctype}\r\n\r\n'.encode('latin1') + raw_body)

            fields = {}
            file_data = None
            filename = None
            file_mime = None
            for part in msg.get_payload():
                name = part.get_param('name', header='content-disposition')
                fname = part.get_filename()
                payload = part.get_payload(decode=True)
                if fname:
                    filename = fname
                    file_data = payload
                    file_mime = part.get_content_type()
                else:
                    fields[name] = payload.decode('utf-8') if payload else ''

            data_emissao = fields.get('data_emissao', '').strip()
            data_vencimento = fields.get('data_vencimento', '').strip()
            if not data_emissao or not data_vencimento:
                self.send_error_json("Informe as datas de emissão e de vencimento.")
                return
            if not file_data or not filename:
                self.send_error_json("Selecione o novo arquivo (PDF, JPG ou PNG).")
                return
            clean_name = _sanitize_upload_filename(filename)
            ext = os.path.splitext(clean_name)[1].lower()
            if ext not in ['.pdf', '.jpg', '.jpeg', '.png']:
                self.send_error_json("Formato inválido. Apenas arquivos PDF, JPG e PNG são permitidos.")
                return
            if not _validate_file_magic(file_data, ext):
                self.send_error_json("Conteúdo do arquivo não corresponde à extensão permitida (PDF, JPG ou PNG).")
                return

            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("SELECT * FROM documents WHERE id = ?", (doc_id,))
            doc = cur.fetchone()
            if not doc:
                conn.close()
                self.send_error_json("Documento não encontrado.", 404)
                return
            if user['role'] == 'fornecedor' and user['supplier_id'] != doc['supplier_id']:
                conn.close()
                self.send_error_json("Acesso não autorizado para outro fornecedor.", 403)
                return

            safe_filename = f"{doc['supplier_id']}_{int(datetime.now().timestamp())}_{clean_name}"
            save_path = _safe_join(UPLOADS_DIR, safe_filename)
            if not save_path:
                conn.close()
                self.send_error_json("Nome de arquivo inválido.", 400)
                return
            with open(save_path, "wb") as f:
                f.write(file_data)

            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            status_val = 'aprovado' if user['role'] in ['admin', 'farmacia', 'compras'] else 'em_analise'

            cur.execute("""
                UPDATE documents
                SET file_path = ?, file_name = ?, file_size = ?, mime_type = ?,
                    data_emissao = ?, data_vencimento = ?,
                    status_validacao = ?, motivo_rejeicao = NULL,
                    uploaded_by_user_id = ?, validated_by_user_id = ?, updated_at = ?
                WHERE id = ?
            """, (
                safe_filename, filename, len(file_data), file_mime or "application/octet-stream",
                data_emissao, data_vencimento,
                status_val, user['id'], user['id'] if status_val == 'aprovado' else None, now,
                doc_id
            ))

            # Recalcula a situação do fornecedor
            recalcular_status_fornecedor(cur, doc['supplier_id'])

            log_audit(user['id'], user['name'], "SUBSTITUIR_DOCUMENTO",
                      f"Documento '{doc['title']}' (ID {doc_id}) do fornecedor ID {doc['supplier_id']} substituído. "
                      f"Arquivo anterior: {doc['file_name']}. Novo vencimento: {data_vencimento}.",
                      ip=self.client_ip(), conn=conn, entity_type='document', entity_id=doc_id,
                      metadata={"title": doc['title'], "supplier_id": doc['supplier_id'],
                                "arquivo_anterior": doc['file_name'], "arquivo_novo": filename,
                                "vencimento_anterior": doc['data_vencimento'], "vencimento_novo": data_vencimento})
            conn.commit()
            conn.close()

            # Só depois de salvar tudo, apaga o arquivo antigo
            try:
                old_path = _safe_join(UPLOADS_DIR, doc['file_path'])
                if old_path and os.path.isfile(old_path):
                    os.remove(old_path)
            except Exception:
                pass

            self.send_json({"success": True, "message": "Documento substituído com sucesso!"})
            return

        # 8. Trigger CRON Verification Cycle Manually (assíncrono: o ciclo pode
        # envolver muitos envios SMTP e não deve prender a requisição HTTP)
        if path == "/api/cron/run":
            user = self.get_current_user()
            if not user or user['role'] != 'admin':
                self.send_error_json("Acesso não autorizado.", 403)
                return

            situacao = iniciar_cron_manual(user['name'])
            if situacao == "ja_em_execucao":
                self.send_json({"status": "already_running", "success": False,
                                "message": "Um ciclo CRON já está em execução no momento."}, status=409)
            else:
                self.send_json({"status": "started", "success": True,
                                "message": "Ciclo CRON iniciado em segundo plano. Os resultados aparecem nas notificações e na auditoria."}, status=202)
            return

        # 9. Update Notification Settings & SMTP
        if path == "/api/notifications/settings":
            user = self.get_current_user()
            if not user or user['role'] != 'admin':
                self.send_error_json("Apenas o Administrador de TI pode alterar as configurações do sistema.", 403)
                return

            data = self.parse_body_json()
            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("SELECT * FROM notification_settings WHERE id = 1")
            atual = dict(cur.fetchone())

            def pick(key):
                v = data.get(key)
                return atual[key] if v is None else v

            # Senha em branco = mantém a senha que já está salva
            senha = data.get('smtp_password') or atual['smtp_password']
            if data.get('enable_live_smtp') is None:
                enable = atual['enable_live_smtp']
            else:
                enable = 1 if data.get('enable_live_smtp') else 0

            cur.execute("""
                UPDATE notification_settings
                SET days_before_1 = ?, days_before_2 = ?, days_before_3 = ?,
                    smtp_host = ?, smtp_port = ?, smtp_user = ?, smtp_password = ?,
                    smtp_from = ?, notify_compras_email = ?, notify_farmacia_email = ?,
                    enable_live_smtp = ?
                WHERE id = 1
            """, (
                int(pick('days_before_1')), int(pick('days_before_2')), int(pick('days_before_3')),
                pick('smtp_host'), int(pick('smtp_port')), pick('smtp_user'), senha,
                pick('smtp_from'), pick('notify_compras_email'), pick('notify_farmacia_email'),
                enable
            ))
            _depois_cfg = {
                'days_before_1': int(pick('days_before_1')), 'days_before_2': int(pick('days_before_2')),
                'days_before_3': int(pick('days_before_3')), 'smtp_host': pick('smtp_host'),
                'smtp_port': int(pick('smtp_port')), 'smtp_user': pick('smtp_user'),
                'smtp_from': pick('smtp_from'), 'notify_compras_email': pick('notify_compras_email'),
                'notify_farmacia_email': pick('notify_farmacia_email'), 'enable_live_smtp': enable,
            }
            _diff_cfg = diff_metadata(atual, _depois_cfg, ignorar={'smtp_password'})
            _meta_cfg = dict(_diff_cfg)
            if senha != atual.get('smtp_password'):
                _meta_cfg['smtp_password'] = {'de': '***', 'para': '***alterada'}
            log_audit(user['id'], user['name'], "CONFIGURACOES_SISTEMA",
                      f"Atualização dos parâmetros do Motor de Notificações e SMTP. Alterações: {resumo_diff(_diff_cfg)}"
                      + ("; smtp_password: alterada" if senha != atual.get('smtp_password') else "") + ".",
                      ip=self.client_ip(), conn=conn, entity_type='settings', entity_id=1,
                      metadata=_meta_cfg)
            conn.commit()
            conn.close()

            self.send_json({"success": True, "message": "Configurações atualizadas com sucesso."})
            return

        # 9b. E-mail de teste do SMTP
        if path == "/api/notifications/test-email":
            user = self.get_current_user()
            if not user or user['role'] != 'admin':
                self.send_error_json("Apenas o Administrador de TI pode testar o envio de e-mail.", 403)
                return

            data = self.parse_body_json()
            destino = data.get('to', '').strip()
            if not destino or '@' not in destino:
                self.send_error_json("Informe um e-mail de destino válido.")
                return

            from app.email_service import send_test_email
            ok, mensagem = send_test_email(destino)
            log_audit(user['id'], user['name'], "TESTE_SMTP",
                      f"Teste de envio de e-mail para {destino}: {'sucesso' if ok else 'falha'}.",
                      ip=self.client_ip(), metadata={"destino": destino, "sucesso": ok})
            self.send_json({"success": ok, "message": mensagem})
            return

        # 10. Manual Backup Creation
        if path == "/api/backups/create":
            user = self.get_current_user()
            if not user or user['role'] not in ['admin', 'compras', 'farmacia']:
                self.send_error_json("Acesso não autorizado.", 403)
                return

            import shutil
            from app.database import backup_completo
            now = datetime.now()
            fname = f"hsa_manual_backup_{now.strftime('%Y%m%d_%H%M%S')}.zip"
            dest = os.path.join(BACKUPS_DIR, fname)
            backup_completo(dest)
            size = os.path.getsize(dest)
            now_str = now.strftime("%Y-%m-%d %H:%M:%S")

            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO backups (filename, size_bytes, type, created_at)
                VALUES (?, ?, 'manual', ?)
            """, (fname, size, now_str))
            backup_id = cur.lastrowid
            log_audit(user['id'], user['name'], "BACKUP_MANUAL", f"Backup snapshot gerado com sucesso: {fname} ({size} bytes).",
                      ip=self.client_ip(), conn=conn, entity_type='backup', entity_id=backup_id,
                      metadata={"filename": fname, "size_bytes": size})
            conn.commit()
            conn.close()

            self.send_json({"success": True, "filename": fname, "size_bytes": size, "created_at": now_str})
            return

        # 11. Create User (Internal Hospital Staff)
        if path == "/api/users":
            user = self.get_current_user()
            if not user or user['role'] not in ['admin', 'compras', 'farmacia']:
                self.send_error_json("Acesso não autorizado.", 403)
                return

            data = self.parse_body_json()
            name = data.get('name', '').strip()
            email_addr = data.get('email', '').strip()
            password = data.get('password', '').strip()
            role = data.get('role', 'compras').strip()

            if not name or not email_addr or not password:
                self.send_error_json("Nome, e-mail e senha são obrigatórios.")
                return

            if role not in ['admin', 'farmacia', 'compras', 'visualizacao']:
                self.send_error_json("Perfil inválido. Escolha Administrador, Farmácia RT, Setor de Compras ou Visualização.")
                return

            if role == 'admin' and user['role'] != 'admin':
                self.send_error_json("Apenas o Administrador pode criar outro administrador.", 403)
                return

            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("SELECT id FROM users WHERE LOWER(email) = LOWER(?)", (email_addr,))
            if cur.fetchone():
                conn.close()
                self.send_error_json("Já existe um usuário cadastrado com este e-mail.")
                return

            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            pwd_hash = hash_password(password)
            cur.execute("""
                INSERT INTO users (name, email, password_hash, role, supplier_id, active, created_at, must_change_password)
                VALUES (?, ?, ?, ?, NULL, 1, ?, 1)
            """, (name, email_addr, pwd_hash, role, now))
            new_id = cur.lastrowid

            # Os destinatários dos alertas do CRON são definidos SOMENTE pelos campos
            # "E-mail do Setor de Compras HSA" / "E-mail da Farmácia RT HSA" da aba
            # Motor CRON (notification_settings) — criar um usuário não os sobrescreve.

            log_audit(user['id'], user['name'], "CRIAR_USUARIO", f"Novo usuário criado: {name} ({email_addr}) com perfil [{role}].",
                      ip=self.client_ip(), conn=conn, entity_type='user', entity_id=new_id,
                      metadata={"name": name, "email": email_addr, "role": role})
            conn.commit()
            conn.close()

            self.send_json({"success": True, "message": "Usuário cadastrado com sucesso!", "user_id": new_id})
            return

        # 12. Toggle User Status
        if path.endswith("/status") and path.startswith("/api/users/"):
            target_id_str = path.split("/")[3]
            if not target_id_str.isdigit():
                self.send_error_json("Usuário inválido.", 400)
                return
            target_id = int(target_id_str)
            user = self.get_current_user()
            if not user or user['role'] != 'admin':
                self.send_error_json("Acesso restrito ao Administrador.", 403)
                return

            if user['id'] == target_id:
                self.send_error_json("Você não pode inativar seu próprio usuário logado.")
                return

            data = self.parse_body_json()
            new_active = 1 if data.get('active', 1) else 0

            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("SELECT active, name, email FROM users WHERE id = ?", (target_id,))
            _alvo = cur.fetchone()
            active_anterior = _alvo['active'] if _alvo else None
            cur.execute("UPDATE users SET active = ? WHERE id = ?", (new_active, target_id))
            status_desc = "ativado" if new_active == 1 else "inativado"
            log_audit(user['id'], user['name'], "ALTERAR_STATUS_USUARIO", f"Usuário ID {target_id} foi {status_desc}.",
                      ip=self.client_ip(), conn=conn, entity_type='user', entity_id=target_id,
                      metadata={"de": active_anterior, "para": new_active,
                                "name": _alvo['name'] if _alvo else None, "email": _alvo['email'] if _alvo else None})
            conn.commit()
            conn.close()

            if new_active == 0:
                destroy_user_sessions(target_id)

            self.send_json({"success": True, "active": new_active})
            return

        self.send_error_json("Endpoint POST não encontrado", 404)

    def do_PUT(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        # Perfil somente leitura: bloqueia qualquer ação de escrita
        if self.is_read_only_user():
            self.send_error_json("Perfil de visualização: ação não permitida.", 403)
            return

        # Update Supplier
        if path.startswith("/api/suppliers/"):
            supp_id_str = path.split("/")[3]
            if not supp_id_str.isdigit():
                self.send_error_json("Fornecedor inválido.", 400)
                return
            supp_id = int(supp_id_str)
            user = self.get_current_user()
            if not user or (user['role'] == 'fornecedor' and user['supplier_id'] != supp_id):
                self.send_error_json("Acesso não autorizado.", 403)
                return

            data = self.parse_body_json()
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("SELECT * FROM suppliers WHERE id = ?", (supp_id,))
            _row_supp = cur.fetchone()
            _antes_supp = dict(_row_supp) if _row_supp else {}
            _campos_supp = ('razao_social', 'nome_fantasia', 'inscricao_estadual', 'email', 'telefone',
                            'contato_responsavel', 'categoria', 'endereco', 'cidade', 'uf', 'cep', 'observacoes')
            cur.execute("""
                UPDATE suppliers
                SET razao_social = ?, nome_fantasia = ?, inscricao_estadual = ?,
                    email = ?, telefone = ?, contato_responsavel = ?, categoria = ?,
                    endereco = ?, cidade = ?, uf = ?, cep = ?, observacoes = ?, updated_at = ?
                WHERE id = ?
            """, (
                data.get('razao_social'), data.get('nome_fantasia'), data.get('inscricao_estadual'),
                data.get('email'), data.get('telefone'), data.get('contato_responsavel'),
                data.get('categoria'), data.get('endereco'), data.get('cidade'), data.get('uf'),
                data.get('cep'), data.get('observacoes'), now, supp_id
            ))
            _depois_supp = {c: data.get(c, _antes_supp.get(c)) for c in _campos_supp}
            _diff_supp = diff_metadata(_antes_supp, _depois_supp)
            log_audit(user['id'], user['name'], "EDITAR_FORNECEDOR",
                      f"Dados cadastrais atualizados para o fornecedor ID {supp_id}. Campos alterados: {resumo_diff(_diff_supp)}.",
                      ip=self.client_ip(), conn=conn, entity_type='supplier', entity_id=supp_id,
                      metadata={"diff": _diff_supp})
            conn.commit()
            conn.close()

            self.send_json({"success": True, "message": "Dados atualizados com sucesso."})
            return

        # Update User (administrador edita todos; os demais, só a própria conta)
        if path.startswith("/api/users/"):
            target_id_str = path.split("/")[3]
            if not target_id_str.isdigit():
                self.send_error_json("Usuário inválido.", 400)
                return
            target_id = int(target_id_str)
            user = self.get_current_user()
            if not user or (user['role'] != 'admin' and user['id'] != target_id):
                self.send_error_json("Você só pode editar a sua própria conta.", 403)
                return

            data = self.parse_body_json()
            name = data.get('name', '').strip()
            email_addr = data.get('email', '').strip()

            if not name or not email_addr:
                self.send_error_json("Nome e e-mail são obrigatórios.")
                return

            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("SELECT * FROM users WHERE id = ?", (target_id,))
            alvo = cur.fetchone()
            if not alvo:
                conn.close()
                self.send_error_json("Usuário não encontrado.", 404)
                return
            cur.execute("SELECT id FROM users WHERE LOWER(email) = LOWER(?) AND id != ?", (email_addr, target_id))
            if cur.fetchone():
                conn.close()
                self.send_error_json("Este e-mail já pertence a outro usuário.")
                return

            mudancas = {"name": name, "email": email_addr}
            senha_nova = None
            # Perfil e senha: somente o administrador, e somente na conta de OUTRA pessoa
            if user['role'] == 'admin' and user['id'] != target_id:
                role = data.get('role', '').strip()
                if alvo['role'] != 'fornecedor' and role in ['admin', 'farmacia', 'compras', 'visualizacao']:
                    mudancas['role'] = role
                senha_nova = data.get('password', '').strip()

            colunas = dict(mudancas)
            if senha_nova:
                colunas['password_hash'] = hash_password(senha_nova)
                colunas['must_change_password'] = 1
                mudancas['must_change_password'] = 1

            campos = ", ".join(f"{c} = ?" for c in colunas)   # nomes fixos definidos acima
            cur.execute(f"UPDATE users SET {campos} WHERE id = ?", (*colunas.values(), target_id))
            _depois_user = {'name': name, 'email': email_addr, 'role': mudancas.get('role', alvo['role'])}
            _diff_user = diff_metadata(dict(alvo), _depois_user)
            _extra_senha = "; senha redefinida pelo administrador" if senha_nova else ""
            log_audit(user['id'], user['name'], "EDITAR_USUARIO",
                      f"Dados do usuário ID {target_id} ({email_addr}) atualizados. Campos alterados: "
                      f"{resumo_diff(_diff_user)}{_extra_senha}.",
                      ip=self.client_ip(), conn=conn, entity_type='user', entity_id=target_id,
                      metadata={"diff": _diff_user, "senha_alterada": bool(senha_nova)})
            conn.commit()
            conn.close()

            # Atualiza quem estiver com sessão aberta; se a senha foi redefinida, invalida sessões antigas
            if senha_nova:
                destroy_user_sessions(target_id)
            else:
                for sessao in SESSIONS.values():
                    if sessao['user']['id'] == target_id:
                        sessao['user'].update(mudancas)

            self.send_json({"success": True, "message": "Usuário atualizado com sucesso."})
            return

        self.send_error_json("Endpoint PUT não encontrado", 404)

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        # Perfil somente leitura: bloqueia qualquer ação de escrita
        if self.is_read_only_user():
            self.send_error_json("Perfil de visualização: ação não permitida.", 403)
            return

        # Delete Supplier (exclusão definitiva)
        if path.startswith("/api/suppliers/"):
            supp_id_str = path.split("/")[3]
            if not supp_id_str.isdigit():
                self.send_error_json("Fornecedor inválido.", 400)
                return
            supp_id = int(supp_id_str)
            user = self.get_current_user()
            if not user or user['role'] not in ['admin', 'compras', 'farmacia']:
                self.send_error_json("Acesso não autorizado para excluir fornecedores.", 403)
                return

            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("SELECT razao_social, cnpj FROM suppliers WHERE id = ?", (supp_id,))
            supp = cur.fetchone()
            if not supp:
                conn.close()
                self.send_error_json("Fornecedor não encontrado.", 404)
                return

            # 1. Apaga os arquivos físicos dos documentos
            cur.execute("SELECT file_path FROM documents WHERE supplier_id = ?", (supp_id,))
            for d in cur.fetchall():
                fp = _safe_join(UPLOADS_DIR, d['file_path'])
                if fp and os.path.exists(fp):
                    try:
                        os.remove(fp)
                    except Exception:
                        pass

            # 2. Apaga os logins de fornecedor vinculados (users.supplier_id não tem FK)
            cur.execute("SELECT id FROM users WHERE supplier_id = ? AND role = 'fornecedor'", (supp_id,))
            linked_user_ids = [r['id'] for r in cur.fetchall()]
            cur.execute("DELETE FROM users WHERE supplier_id = ? AND role = 'fornecedor'", (supp_id,))

            # 3. Apaga o fornecedor (documents some em cascata; notifications_log fica com supplier_id NULL)
            cur.execute("DELETE FROM suppliers WHERE id = ?", (supp_id,))

            log_audit(user['id'], user['name'], "EXCLUSAO_FORNECEDOR",
                      f"Fornecedor '{supp['razao_social']}' (CNPJ {supp['cnpj']}, ID {supp_id}) excluído definitivamente, com seus documentos e acessos.",
                      ip=self.client_ip(), conn=conn, entity_type='supplier', entity_id=supp_id,
                      metadata={"razao_social": supp['razao_social'], "cnpj": supp['cnpj']})
            conn.commit()
            conn.close()

            for uid in linked_user_ids:
                destroy_user_sessions(uid)

            self.send_json({"success": True, "message": "Fornecedor excluído definitivamente."})
            return

        # Delete User
        if path.startswith("/api/users/"):
            target_id_str = path.split("/")[3]
            if not target_id_str.isdigit():
                self.send_error_json("Usuário inválido.", 400)
                return
            target_id = int(target_id_str)
            user = self.get_current_user()
            if not user or user['role'] != 'admin':
                self.send_error_json("Acesso restrito ao Administrador.", 403)
                return

            if user['id'] == target_id:
                self.send_error_json("Você não pode excluir sua própria conta.")
                return

            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("SELECT name, email FROM users WHERE id = ?", (target_id,))
            target = cur.fetchone()
            if target:
                cur.execute("DELETE FROM users WHERE id = ?", (target_id,))
                log_audit(user['id'], user['name'], "EXCLUSAO_USUARIO", f"Usuário {target['name']} ({target['email']}) excluído.",
                          ip=self.client_ip(), conn=conn, entity_type='user', entity_id=target_id,
                          metadata={"name": target['name'], "email": target['email']})
                conn.commit()
            conn.close()

            destroy_user_sessions(target_id)
            self.send_json({"success": True, "message": "Usuário removido."})
            return

        # Delete Document
        if path.startswith("/api/documents/"):
            doc_id_str = path.split("/")[3]
            if not doc_id_str.isdigit():
                self.send_error_json("Documento inválido.", 400)
                return
            doc_id = int(doc_id_str)
            user = self.get_current_user()
            if not user or user['role'] not in ['admin', 'compras', 'farmacia']:
                self.send_error_json("Acesso não autorizado para exclusão de documento.", 403)
                return

            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("SELECT file_path, title, supplier_id FROM documents WHERE id = ?", (doc_id,))
            doc = cur.fetchone()
            if doc:
                filepath = _safe_join(UPLOADS_DIR, doc['file_path'])
                if filepath and os.path.exists(filepath):
                    try:
                        os.remove(filepath)
                    except Exception:
                        pass
                cur.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
                recalcular_status_fornecedor(cur, doc['supplier_id'])
                log_audit(user['id'], user['name'], "EXCLUSAO_DOCUMENTO", f"Documento '{doc['title']}' (ID {doc_id}) excluído do sistema.",
                          ip=self.client_ip(), conn=conn, entity_type='document', entity_id=doc_id,
                          metadata={"title": doc['title'], "supplier_id": doc['supplier_id'], "file_name": doc['file_path']})
                conn.commit()
            conn.close()

            self.send_json({"success": True, "message": "Documento removido."})
            return

        # Delete Backup (arquivo .zip + registro) - somente Administrador
        if path.startswith("/api/backups/"):
            user = self.get_current_user()
            if not user or user['role'] != 'admin':
                self.send_error_json("Apenas o Administrador pode apagar backups.", 403)
                return

            backup_id_str = path[len("/api/backups/"):].strip("/")
            if not backup_id_str.isdigit():
                self.send_error_json("Backup não encontrado.", 404)
                return
            backup_id = int(backup_id_str)

            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("SELECT id, filename, size_bytes, type FROM backups WHERE id = ?", (backup_id,))
            backup = cur.fetchone()
            if not backup:
                conn.close()
                self.send_error_json("Backup não encontrado.", 404)
                return

            # _safe_join(): nunca sai da pasta de backups, mesmo se o nome estiver adulterado no banco
            filepath = _safe_join(BACKUPS_DIR, backup['filename'])
            if filepath and os.path.isfile(filepath):
                try:
                    os.remove(filepath)
                except OSError as e:
                    conn.close()
                    self.send_error_json(f"Não foi possível apagar o arquivo do backup: {e}", 500)
                    return

            cur.execute("DELETE FROM backups WHERE id = ?", (backup_id,))
            log_audit(user['id'], user['name'], "EXCLUSAO_BACKUP",
                      f"Backup '{backup['filename']}' (tipo {backup['type']}, {backup['size_bytes']} bytes, ID {backup_id}) apagado pelo Administrador.",
                      ip=self.client_ip(), conn=conn, entity_type='backup', entity_id=backup_id,
                      metadata={"filename": backup['filename'], "type": backup['type'], "size_bytes": backup['size_bytes']})
            conn.commit()
            conn.close()

            self.send_json({"success": True, "message": "Backup apagado com sucesso.", "filename": backup['filename']})
            return

        self.send_error_json("Endpoint DELETE não encontrado", 404)
