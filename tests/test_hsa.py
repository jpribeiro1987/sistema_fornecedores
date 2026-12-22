"""
Automated Unit and Functional Tests for Hospital Santo Antônio Platform (Clean Mode)
Validates clean database, user creation, business rules, and security.
"""
import sys
import os
import unittest
from datetime import datetime, date, timedelta

# Ensure project root is in sys.path
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from app.database import get_db_connection, init_db, hash_password
from app.auth import authenticate_user, create_session, get_session_user
from app.email_service import build_alert_email_html
from app.cron import run_cron_cycle

class TestHSASystem(unittest.TestCase):
    def setUp(self):
        init_db()

    def test_clean_database_initialization(self):
        conn = get_db_connection()
        cur = conn.cursor()

        # Check initial admin exists
        cur.execute("SELECT COUNT(*) as c FROM users")
        self.assertGreaterEqual(cur.fetchone()['c'], 1)

        # Check regulatory document types exist
        cur.execute("SELECT COUNT(*) as c FROM document_types")
        self.assertGreaterEqual(cur.fetchone()['c'], 8)

        # Check settings exist
        cur.execute("SELECT COUNT(*) as c FROM notification_settings")
        self.assertEqual(cur.fetchone()['c'], 1)

        conn.close()

    def test_user_creation_and_authentication(self):
        # Admin login
        admin = authenticate_user("admin", "admin123")
        self.assertIsNotNone(admin)
        self.assertEqual(admin['role'], "admin")

        # Session creation
        token = create_session(admin)
        self.assertIsNotNone(token)
        sess_user = get_session_user(token)
        self.assertEqual(sess_user['email'], "admin")

        # Create new hospital user (Farmacêutica)
        conn = get_db_connection()
        cur = conn.cursor()
        test_email = "farmaceutica.teste@hospitalsantoantonio.org.br"
        cur.execute("DELETE FROM users WHERE email = ?", (test_email,))
        cur.execute("""
            INSERT INTO users (name, email, password_hash, role, supplier_id, active, created_at)
            VALUES (?, ?, ?, 'farmacia', NULL, 1, ?)
        """, ("Farmacêutica de Plantão", test_email, hash_password("senha123"), datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        conn.commit()
        conn.close()

        # Authenticate created user
        new_user = authenticate_user(test_email, "senha123")
        self.assertIsNotNone(new_user)
        self.assertEqual(new_user['role'], "farmacia")

    def test_cron_cycle_clean(self):
        # Run CRON cycle on clean database
        result = run_cron_cycle(is_manual=True, triggered_by_user="Test Harness")
        self.assertEqual(result['status'], "success")
        self.assertIsNone(result['backup_created'])

    def test_email_template_generation(self):
        html = build_alert_email_html(
            supplier_name="Fornecedor Hospitalar Real",
            doc_title="Alvará Sanitário",
            doc_type="Licença VISA",
            data_venc="2026-11-20",
            days_left=15,
            alert_type="15_dias"
        )
        self.assertIn("HOSPITAL SANTO ANTÔNIO", html)
        self.assertIn("Fornecedor Hospitalar Real", html)
        self.assertIn("15 DIAS", html)

if __name__ == "__main__":
    unittest.main()
