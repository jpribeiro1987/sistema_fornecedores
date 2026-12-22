"""
Testes do motor CRON otimizado (2 fases, sessão SMTP única, dedup em lote,
trava de concorrência e métricas). Usa banco temporário isolado via
app.database.DB_PATH, com SMTP desativado por padrão (modo simulado).
"""
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import app.database as dbmod
from app.database import get_db_connection, init_db
from app.cron import run_cron_cycle, iniciar_cron_manual, _CRON_LOCK
from app.email_service import SessaoSMTP, smtp_habilitado


def _d(days):
    return (datetime.now().date() + timedelta(days=days)).strftime("%Y-%m-%d")


class TestCronOtimizado(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._db_backup = dbmod.DB_PATH
        dbmod.DB_PATH = os.path.join(self._tmp.name, "cron_test.db")
        init_db()

    def tearDown(self):
        dbmod.DB_PATH = self._db_backup
        self._tmp.cleanup()

    def _fornecedor(self, razao, status='regular'):
        conn = get_db_connection(); cur = conn.cursor()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cur.execute("INSERT INTO suppliers (razao_social, cnpj, email, categoria, status, created_at, updated_at) "
                    "VALUES (?, ?, 'x@x.com', 'Materiais', ?, ?, ?)",
                    (razao, razao[:14].ljust(14, '0'), status, now, now))
        sid = cur.lastrowid
        conn.commit(); conn.close()
        return sid

    def _documento(self, supplier_id, vencimento, titulo="Doc"):
        conn = get_db_connection(); cur = conn.cursor()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cur.execute("INSERT INTO documents (supplier_id, doc_type_code, title, file_path, file_name, "
                    "file_size, mime_type, data_emissao, data_vencimento, created_at, updated_at) "
                    "VALUES (?, 'ALVARA_SANITARIO', ?, 'f.pdf', 'f.pdf', 1, 'application/pdf', '2026-01-01', ?, ?, ?)",
                    (supplier_id, titulo, vencimento, now, now))
        did = cur.lastrowid
        conn.commit(); conn.close()
        return did

    def _status(self, supplier_id):
        conn = get_db_connection()
        s = conn.execute("SELECT status FROM suppliers WHERE id = ?", (supplier_id,)).fetchone()['status']
        conn.close()
        return s

    def _contar_notificacoes(self):
        conn = get_db_connection()
        n = conn.execute("SELECT COUNT(*) AS n FROM notifications_log").fetchone()['n']
        conn.close()
        return n

    def test_ciclo_alerta_vencido_e_dedup(self):
        sid = self._fornecedor("Fornecedor A")
        self._documento(sid, _d(-1), "Alvara vencido")
        res = run_cron_cycle(is_manual=True, triggered_by_user="Teste")
        self.assertEqual(res['status'], 'success')
        self.assertEqual(res['documents_in_alert'], 1)
        self.assertEqual(res['alerts_dispatched'], 2)  # fornecedor + compras (simulado)
        self.assertEqual(res['smtp_failures'], 0)
        self.assertEqual(self._contar_notificacoes(), 2)
        self.assertEqual(self._status(sid), 'irregular')
        self.assertIn('duration_ms', res)

        # Segundo ciclo no mesmo dia: dedup em lote impede reenvio.
        res2 = run_cron_cycle(is_manual=True, triggered_by_user="Teste")
        self.assertEqual(res2['alerts_dispatched'], 0)
        self.assertEqual(self._contar_notificacoes(), 2)

    def test_dedup_ignora_falha_permite_retry(self):
        sid = self._fornecedor("Fornecedor B")
        did = self._documento(sid, _d(-2))
        conn = get_db_connection(); cur = conn.cursor()
        cur.execute("INSERT INTO notifications_log (supplier_id, document_id, recipient_email, "
                    "recipient_type, subject, body_html, alert_type, status, sent_at) "
                    "VALUES (?, ?, 'x@x.com', 'fornecedor', 's', 'b', 'vencido', 'falha', ?)",
                    (sid, did, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        conn.commit(); conn.close()
        res = run_cron_cycle(is_manual=True, triggered_by_user="Teste")
        self.assertEqual(res['alerts_dispatched'], 2)  # tentou de novo apesar da falha de hoje

    def test_status_agregado(self):
        s_vencido = self._fornecedor("Vencido")
        self._documento(s_vencido, _d(-5))
        s_ok = self._fornecedor("Ok", status='irregular')
        self._documento(s_ok, _d(90))
        s_sem_doc = self._fornecedor("SemDocs", status='regular')
        run_cron_cycle(is_manual=True, triggered_by_user="Teste")
        self.assertEqual(self._status(s_vencido), 'irregular')
        self.assertEqual(self._status(s_ok), 'regular')
        self.assertEqual(self._status(s_sem_doc), 'irregular')

    def test_filtro_sql_so_faixas_de_alerta(self):
        sid = self._fornecedor("Faixas")
        self._documento(sid, _d(30))   # faixa 30 dias: em alerta
        self._documento(sid, _d(45))   # fora das faixas: não conta
        res = run_cron_cycle(is_manual=True, triggered_by_user="Teste")
        self.assertEqual(res['documents_in_alert'], 1)
        self.assertEqual(res['total_documents_checked'], 2)

    def test_lock_bloqueia_segunda_execucao(self):
        self.assertTrue(_CRON_LOCK.acquire(blocking=False))
        try:
            res = run_cron_cycle(is_manual=True, triggered_by_user="Teste")
            self.assertEqual(res['status'], 'already_running')
            self.assertEqual(iniciar_cron_manual("Teste"), "ja_em_execucao")
        finally:
            _CRON_LOCK.release()

    def test_iniciar_cron_manual_assincrono(self):
        sid = self._fornecedor("Async")
        self._documento(sid, _d(-1))
        self.assertEqual(iniciar_cron_manual("Teste Async"), "iniciado")
        prazo = time.time() + 10
        while time.time() < prazo and _CRON_LOCK.locked():
            time.sleep(0.05)
        self.assertFalse(_CRON_LOCK.locked())
        self.assertEqual(self._contar_notificacoes(), 2)

    def test_sessao_smtp_falha_rapida(self):
        off = {'enable_live_smtp': 0, 'smtp_host': 'h', 'smtp_user': 'u', 'smtp_password': '',
               'smtp_port': 587, 'smtp_from': 'a@b'}
        self.assertFalse(smtp_habilitado(off))
        with SessaoSMTP(off) as s:
            self.assertTrue(s.enviar("s", "d@d.com", "<p>x</p>"))  # simulado

        ruim = dict(off, enable_live_smtp=1, smtp_host='127.0.0.1', smtp_port=9)
        self.assertTrue(smtp_habilitado(ruim))
        inicio = time.time()
        with SessaoSMTP(ruim) as s:
            self.assertFalse(s.enviar("s", "d@d.com", "<p>x</p>"))
            self.assertFalse(s.enviar("s", "d@d.com", "<p>x</p>"))  # sem nova tentativa de conexão
        self.assertLess(time.time() - inicio, 5)


if __name__ == "__main__":
    unittest.main()
