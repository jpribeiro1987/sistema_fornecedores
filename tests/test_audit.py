"""
Testes da trilha de auditoria otimizada (índices, estrutura, diff, imutabilidade,
retenção com arquivamento e filtros da API). Usa um banco temporário isolado:
app.database.DB_PATH é redirecionado antes de init_db().
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import app.database as dbmod
from app.database import get_db_connection, init_db
from app.auth import log_audit, diff_metadata, resumo_diff, categoria_acao
from app.cron import arquivar_logs_expirados, RETENCAO_AUDITORIA_DIAS
from app.server import montar_filtro_auditoria


class TestAuditTrail(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._db_backup = dbmod.DB_PATH
        dbmod.DB_PATH = os.path.join(self._tmp.name, "audit_test.db")
        init_db()

    def tearDown(self):
        dbmod.DB_PATH = self._db_backup
        self._tmp.cleanup()

    def _inserir_legado(self, action, dias_atras):
        conn = get_db_connection()
        ts = (datetime.now() - timedelta(days=dias_atras)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "INSERT INTO audit_logs (user_name, action, details, created_at) VALUES ('Teste', ?, 'detalhe', ?)",
            (action, ts))
        conn.commit()
        conn.close()

    def test_log_audit_estruturado(self):
        log_audit(7, "Maria", "EDITAR_FORNECEDOR", "Fornecedor atualizado.",
                  ip="10.0.0.5", entity_type="supplier", entity_id=42,
                  metadata={"diff": {"email": {"de": "a@x", "para": "b@x"}}})
        conn = get_db_connection()
        row = conn.execute("SELECT * FROM audit_logs WHERE action = 'EDITAR_FORNECEDOR'").fetchone()
        conn.close()
        self.assertEqual(row['category'], 'cadastro')
        self.assertEqual(row['entity_type'], 'supplier')
        self.assertEqual(row['entity_id'], 42)
        self.assertEqual(row['ip_address'], '10.0.0.5')
        self.assertEqual(json.loads(row['metadata'])['diff']['email']['para'], 'b@x')

    def test_categorias(self):
        self.assertEqual(categoria_acao("LOGIN_FALHA"), "seguranca")
        self.assertEqual(categoria_acao("EXPORTACAO_AUDITORIA_CSV"), "exportacao")
        self.assertEqual(categoria_acao("BACKUP_SEMANAL"), "backup")
        self.assertEqual(categoria_acao("DESCONHECIDA"), "outros")

    def test_diff_metadata_e_resumo(self):
        antes = {"email": "a@x", "telefone": "1", "password_hash": "h1"}
        depois = {"email": "b@x", "telefone": "1", "password_hash": "h2"}
        diff = diff_metadata(antes, depois, ignorar={'password_hash'})
        self.assertEqual(list(diff.keys()), ['email'])
        self.assertIn("a@x", resumo_diff(diff))
        self.assertEqual(resumo_diff({}), "sem alterações de campos")

    def test_update_proibido(self):
        log_audit(1, "Admin", "LOGIN", "login")
        conn = get_db_connection()
        with self.assertRaises(sqlite3.Error):
            conn.execute("UPDATE audit_logs SET details = 'adulterado'")
        conn.rollback()
        conn.close()

    def test_delete_recente_proibido_mas_expirado_permitido(self):
        self._inserir_legado("LOGIN", 1)        # recente: bloqueado
        self._inserir_legado("LOGIN", 200)      # expirado (>180d): permitido pela trigger
        self._inserir_legado("EXCLUSAO_FORNECEDOR", 400)  # permanente: bloqueado mesmo antigo
        conn = get_db_connection()
        with self.assertRaises(sqlite3.Error):
            conn.execute("DELETE FROM audit_logs WHERE action = 'LOGIN' AND created_at > datetime('now', 'localtime', '-10 days')")
        conn.rollback()
        with self.assertRaises(sqlite3.Error):
            conn.execute("DELETE FROM audit_logs WHERE action = 'EXCLUSAO_FORNECEDOR'")
        conn.rollback()
        cur = conn.cursor()
        cur.execute("DELETE FROM audit_logs WHERE action = 'LOGIN' AND created_at < datetime('now', 'localtime', '-180 days')")
        self.assertEqual(cur.rowcount, 1)
        conn.commit()
        conn.close()

    def test_arquivar_logs_expirados_gera_csv_e_remove(self):
        self._inserir_legado("LOGOUT", 200)
        self._inserir_legado("BACKUP_SEMANAL", 400)
        self._inserir_legado("LOGIN", 2)  # dentro da retenção: fica
        conn = get_db_connection()
        cur = conn.cursor()
        removidos = arquivar_logs_expirados(cur, diretorio=self._tmp.name)
        conn.commit()
        restantes = cur.execute(
            "SELECT COUNT(*) AS n FROM audit_logs WHERE action IN ('LOGOUT', 'BACKUP_SEMANAL')").fetchone()['n']
        conn.close()
        self.assertEqual(removidos, 2)
        self.assertEqual(restantes, 0)
        arquivos = [f for f in os.listdir(self._tmp.name) if f.startswith("audit_arquivo_")]
        self.assertEqual(len(arquivos), 1)
        with open(os.path.join(self._tmp.name, arquivos[0]), encoding="utf-8-sig") as f:
            conteudo = f.read()
        self.assertIn("LOGOUT", conteudo)
        self.assertIn("BACKUP_SEMANAL", conteudo)

    def test_retencao_alinhada_entre_cron_e_trigger(self):
        # LOGIN/LOGOUT/CRON = 180d e BACKUP_SEMANAL = 365d (espelha database.py)
        self.assertEqual(RETENCAO_AUDITORIA_DIAS["LOGIN"], 180)
        self.assertEqual(RETENCAO_AUDITORIA_DIAS["BACKUP_SEMANAL"], 365)
        self.assertNotIn("LOGIN_FALHA", RETENCAO_AUDITORIA_DIAS)  # falha é permanente

    def test_filtro_oculta_cron_por_padrao(self):
        where, params = montar_filtro_auditoria({})
        self.assertIn("CRON_MONITORAMENTO", where)
        self.assertEqual(params, [])
        where2, _ = montar_filtro_auditoria({'include_system': ['1']})
        self.assertNotIn("CRON_MONITORAMENTO", where2)
        where3, params3 = montar_filtro_auditoria({'action': ['LOGIN']})
        self.assertIn("action = ?", where3)
        self.assertEqual(params3, ['LOGIN'])

    def test_filtro_busca_e_periodo(self):
        where, params = montar_filtro_auditoria(
            {'q': ['maria'], 'from': ['2026-01-01'], 'to': ['2026-01-31']})
        self.assertIn("details LIKE ?", where)
        self.assertIn('%maria%', params)
        self.assertIn("2026-01-01 00:00:00", params)
        self.assertIn("2026-01-31 23:59:59", params)


if __name__ == "__main__":
    unittest.main()
