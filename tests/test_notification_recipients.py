"""
Regressão: os destinatários dos alertas do CRON são definidos somente pelos campos
"E-mail do Setor de Compras HSA" / "E-mail da Farmácia RT HSA" (notification_settings).
Criar um usuário compras/farmacia NÃO pode sobrescrever esses campos.
Usa banco temporário + servidor HTTP em porta efêmera.
"""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.request
import urllib.error
from http.server import HTTPServer

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import app.database as dbmod
from app.database import init_db, get_db_connection
from app.server import HSAHandler


class TestNotificationRecipients(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._db_backup = dbmod.DB_PATH
        dbmod.DB_PATH = os.path.join(self._tmp.name, "recipients_test.db")
        init_db()
        # Valores de referência nos campos da Parametrização do CRON
        conn = get_db_connection()
        conn.execute("UPDATE notification_settings SET notify_compras_email='compras@hosp.example', "
                     "notify_farmacia_email='farmacia@hosp.example' WHERE id=1")
        conn.commit(); conn.close()
        self._srv = HTTPServer(("127.0.0.1", 0), HSAHandler)
        self._port = self._srv.server_address[1]
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()
        self._cookie = self._login()

    def tearDown(self):
        self._srv.shutdown()
        dbmod.DB_PATH = self._db_backup
        self._tmp.cleanup()

    def _req(self, method, path, body=None, cookie=None):
        r = urllib.request.Request(
            f"http://127.0.0.1:{self._port}{path}", method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json", **({"Cookie": cookie} if cookie else {})})
        try:
            with urllib.request.urlopen(r) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def _login(self):
        s, h, _ = self._req("POST", "/api/auth/login",
                            {"email": "admin", "password": "admin123"})
        assert s == 200
        return h.get("Set-Cookie", "").split(";")[0]

    def test_criar_usuario_nao_sobrescreve_destinatarios(self):
        for role, email in [("compras", "pessoa.compras@hosp.example"),
                            ("farmacia", "pessoa.farmacia@hosp.example")]:
            s, _, b = self._req("POST", "/api/users",
                                {"name": f"Usuário {role}", "email": email,
                                 "password": "senha12345", "role": role},
                                cookie=self._cookie)
            self.assertEqual(s, 200, b.decode())

        s, _, b = self._req("GET", "/api/notifications/settings", cookie=self._cookie)
        data = json.loads(b)
        self.assertEqual(data['notify_compras_email'], 'compras@hosp.example')
        self.assertEqual(data['notify_farmacia_email'], 'farmacia@hosp.example')

    def test_campos_salvos_definem_destinatarios(self):
        s, _, b = self._req("POST", "/api/notifications/settings",
                            {"notify_compras_email": "novo.compras@hosp.example",
                             "notify_farmacia_email": "novo.farmacia@hosp.example"},
                            cookie=self._cookie)
        self.assertEqual(s, 200, b.decode())
        s, _, b = self._req("GET", "/api/notifications/settings", cookie=self._cookie)
        data = json.loads(b)
        self.assertEqual(data['notify_compras_email'], 'novo.compras@hosp.example')
        self.assertEqual(data['notify_farmacia_email'], 'novo.farmacia@hosp.example')


if __name__ == "__main__":
    unittest.main()
