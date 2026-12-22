"""
Regressão SMTP: servidor sem STARTTLS não deve abortar o envio, e o campo
Remetente só com nome de exibição deve ser montado com a conta autenticada
(servidor rejeita remetente não pertencente ao usuário: erro 553).
"""
import os
import sys
import unittest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from app.email_service import _remetente, _ativar_starttls


class _FakeServer:
    def __init__(self, starttls=False):
        self._starttls = starttls
        self.starttls_called = False

    def ehlo(self):
        return (250, b"ok")

    def has_extn(self, name):
        return self._starttls and name.lower() == "starttls"

    def starttls(self, context=None):
        self.starttls_called = True
        self.starttls_context = context


class TestRemetente(unittest.TestCase):
    def test_apenas_nome_usa_conta_autenticada(self):
        s = {'smtp_from': 'Sistema de Fornecedores HSA', 'smtp_user': 'julia@hosp.example'}
        header, envelope = _remetente(s)
        self.assertEqual(header, 'Sistema de Fornecedores HSA <julia@hosp.example>')
        self.assertEqual(envelope, 'julia@hosp.example')

    def test_header_completo_preservado(self):
        s = {'smtp_from': 'Sistema <alertas@hosp.example>', 'smtp_user': 'julia@hosp.example'}
        header, envelope = _remetente(s)
        self.assertEqual(header, 'Sistema <alertas@hosp.example>')
        self.assertEqual(envelope, 'alertas@hosp.example')

    def test_nome_e_email_sem_colchetes(self):
        s = {'smtp_from': 'Sistema de Fornecedores HSA julia@hosp.example',
             'smtp_user': 'julia@hosp.example'}
        header, envelope = _remetente(s)
        self.assertEqual(header, 'Sistema de Fornecedores HSA <julia@hosp.example>')
        self.assertEqual(envelope, 'julia@hosp.example')

    def test_email_puro(self):
        s = {'smtp_from': 'alertas@hosp.example', 'smtp_user': 'julia@hosp.example'}
        self.assertEqual(_remetente(s), ('alertas@hosp.example', 'alertas@hosp.example'))

    def test_from_vazio_usa_conta(self):
        s = {'smtp_from': '', 'smtp_user': 'julia@hosp.example'}
        self.assertEqual(_remetente(s), ('julia@hosp.example', 'julia@hosp.example'))


class TestStartTLSCondicional(unittest.TestCase):
    def test_servidor_sem_starttls_nao_forca(self):
        fake = _FakeServer(starttls=False)
        self.assertFalse(_ativar_starttls(fake))
        self.assertFalse(fake.starttls_called)

    def test_servidor_com_starttls_negocia(self):
        fake = _FakeServer(starttls=True)
        self.assertTrue(_ativar_starttls(fake))
        self.assertTrue(fake.starttls_called)


if __name__ == "__main__":
    unittest.main()
