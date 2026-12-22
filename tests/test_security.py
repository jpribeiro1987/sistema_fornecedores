"""Testes automatizados das correções de segurança do sistema HSA."""
import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import HTTPServer

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import app.database as dbmod
from app.database import (init_db, get_db_connection, hash_password, verify_password,
                          _legacy_hash_password)
from app.auth import (authenticate_user, create_session, get_session_user,
                      destroy_user_sessions, SESSIONS)
from app.email_service import build_alert_email_html
from app.server import (HSAHandler, _sanitize_csv_cell, _safe_join,
                        _validate_file_magic, _LOGIN_FAILURES)


class TestSecurityFixes(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._db_backup = dbmod.DB_PATH
        dbmod.DB_PATH = os.path.join(self._tmp.name, "sec_test.db")
        init_db()
        _LOGIN_FAILURES.clear()
        self._srv = HTTPServer(("127.0.0.1", 0), HSAHandler)
        self._port = self._srv.server_address[1]
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self._srv.shutdown()
        self._srv.server_close()
        dbmod.DB_PATH = self._db_backup
        SESSIONS.clear()
        _LOGIN_FAILURES.clear()
        self._tmp.cleanup()

    def _req(self, method, path, body=None, cookie=None):
        headers = {"Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        conn = http.client.HTTPConnection("127.0.0.1", self._port, timeout=10)
        try:
            payload = json.dumps(body).encode() if body is not None else None
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, resp.headers, data
        finally:
            conn.close()

    def test_pbkdf2_random_salt_and_legacy_rehash(self):
        h1 = hash_password("SenhaForte123")
        h2 = hash_password("SenhaForte123")
        self.assertTrue(h1.startswith("pbkdf2_sha256$"))
        self.assertNotEqual(h1, h2)
        ok, rehash = verify_password("SenhaForte123", h1)
        self.assertTrue(ok)
        self.assertFalse(rehash)
        bad, _ = verify_password("Errada", h1)
        self.assertFalse(bad)

        # Migração transparente de hash legado SHA-256
        conn = get_db_connection()
        conn.execute(
            "INSERT INTO users (name, email, password_hash, role, active, created_at) "
            "VALUES ('Legado', 'legado@hsa.test', ?, 'compras', 1, '2026-01-01 00:00:00')",
            (_legacy_hash_password("legacyPass1"),),
        )
        conn.commit()
        conn.close()

        user = authenticate_user("legado@hsa.test", "legacyPass1")
        self.assertIsNotNone(user)
        conn = get_db_connection()
        new_hash = conn.execute(
            "SELECT password_hash FROM users WHERE email = 'legado@hsa.test'"
        ).fetchone()["password_hash"]
        conn.close()
        self.assertTrue(new_hash.startswith("pbkdf2_sha256$"))

    def test_session_token_entropy_and_invalidation(self):
        u = {"id": 999, "name": "Teste", "email": "t@hsa.test", "role": "compras"}
        t1 = create_session(u)
        t2 = create_session(u)
        self.assertNotEqual(t1, t2)
        self.assertGreaterEqual(len(t1), 40)
        destroy_user_sessions(999, keep_token=t1)
        self.assertIsNotNone(get_session_user(t1))
        self.assertIsNone(get_session_user(t2))

    def test_unauthenticated_get_endpoints_return_401(self):
        for ep in (
            "/api/dashboard/stats",
            "/api/suppliers",
            "/api/suppliers/1",
            "/api/document-types",
            "/api/documents",
            "/api/notifications",
        ):
            status, headers, _ = self._req("GET", ep)
            self.assertEqual(status, 401, f"{ep} deveria exigir autenticação (retornou {status})")
            self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(headers.get("X-Frame-Options"), "SAMEORIGIN")
            self.assertIsNone(headers.get("Access-Control-Allow-Origin"))

    def test_login_rate_limiting(self):
        for _ in range(10):
            s, _, _ = self._req("POST", "/api/auth/login",
                                {"email": "admin", "password": "wrong"})
            self.assertEqual(s, 401)
        s, _, _ = self._req("POST", "/api/auth/login",
                            {"email": "admin", "password": "wrong"})
        self.assertEqual(s, 429)

    def test_csv_injection_sanitization(self):
        self.assertEqual(_sanitize_csv_cell("=CMD|' /C calc'!A0"), "'=CMD|' /C calc'!A0")
        self.assertEqual(_sanitize_csv_cell("+1+1"), "'+1+1")
        self.assertEqual(_sanitize_csv_cell("-2+3"), "'-2+3")
        self.assertEqual(_sanitize_csv_cell("@SUM(A1:A2)"), "'@SUM(A1:A2)")
        self.assertEqual(_sanitize_csv_cell("Empresa Normal"), "Empresa Normal")

    def test_safe_join_blocks_traversal(self):
        base = self._tmp.name
        self.assertIsNotNone(_safe_join(base, "doc.pdf"))
        res = _safe_join(base, "../../etc/passwd")
        self.assertIsNotNone(res)
        self.assertEqual(os.path.dirname(res), os.path.realpath(base))
        self.assertIsNone(_safe_join(base, ""))
        self.assertIsNone(_safe_join(base, ".."))

    def test_file_magic_validation(self):
        self.assertTrue(_validate_file_magic(b"%PDF-1.7\n...", ".pdf"))
        self.assertFalse(_validate_file_magic(b"<html><script>", ".pdf"))
        self.assertTrue(_validate_file_magic(b"\xff\xd8\xff\xe0abc", ".jpg"))
        self.assertFalse(_validate_file_magic(b"not a jpeg", ".jpeg"))
        self.assertTrue(_validate_file_magic(b"\x89PNG\r\n\x1a\nxyz", ".png"))
        self.assertFalse(_validate_file_magic(b"fake", ".png"))

    def test_email_html_escaping(self):
        html_out = build_alert_email_html(
            supplier_name='<script>alert(1)</script>',
            doc_title='<img src=x onerror=alert(2)>',
            doc_type='<b>VISA</b>',
            data_venc='2026-12-31',
            days_left=10,
            alert_type='15_dias',
        )
        self.assertNotIn("<script>alert(1)</script>", html_out)
        self.assertNotIn("<img src=x onerror=alert(2)>", html_out)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_out)
        self.assertIn("&lt;img src=x onerror=alert(2)&gt;", html_out)

    def test_index_html_uses_sandboxed_iframe_for_email_viewer(self):
        tpl = os.path.join(BASE_DIR, "app", "templates", "index.html")
        with open(tpl, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertIn("setAttribute('sandbox', '')", content)
        self.assertNotIn("emailViewerContent').innerHTML = htmlBody", content)


if __name__ == "__main__":
    unittest.main()
