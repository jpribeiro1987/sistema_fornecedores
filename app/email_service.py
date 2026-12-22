"""
Email service module for Hospital Santo Antônio
Handles SMTP delivery and local audit mailbox recording.
"""
import html
import os
import re
import smtplib
import sqlite3
import ssl
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formatdate, make_msgid
from datetime import datetime
from app.database import get_db_connection
# Em produção, troque pelo endereço real, ex.: "http://192.168.0.10:8800" ou "https://fornecedores.hospital.org.br"
BASE_URL = os.environ.get("HSA_BASE_URL", "http://localhost:8800")

def build_alert_email_html(supplier_name: str, doc_title: str, doc_type: str, data_venc: str, days_left: int, alert_type: str) -> str:
    """Generates an official styled email template for Hospital Santo Antônio."""
    safe_supplier = html.escape(str(supplier_name or ""))
    safe_doc_title = html.escape(str(doc_title or ""))
    safe_doc_type = html.escape(str(doc_type or ""))
    safe_data_venc = html.escape(str(data_venc or ""))
    
    if days_left < 0:
        badge_color = "#ef4444"
        badge_text = f"DOCUMENTO VENCIDO HÁ {abs(days_left)} DIAS"
        alert_headline = "Atenção Crítica: Documento Vencido"
        intro_text = f"Informamos que o documento abaixo encontra-se <strong>VENCIDO</strong>, o que pode inviabilizar o fornecimento e compras junto ao Hospital Santo Antônio."
    elif days_left == 0:
        badge_color = "#dc2626"
        badge_text = "VENCE HOJE"
        alert_headline = "Atenção: Documento Vence Hoje"
        intro_text = f"Informamos que o documento abaixo atinge sua data limite de validade <strong>HOJE</strong>."
    elif days_left <= 7:
        badge_color = "#ea580c"
        badge_text = f"URGENTE: VENCE EM {days_left} DIAS"
        alert_headline = f"Alerta Urgente de Vencimento ({days_left} dias)"
        intro_text = f"Constatamos que o documento abaixo vencerá nos próximos dias. Solicitamos o envio imediato da via atualizada ao hospital, conforme as instruções abaixo."
    elif days_left <= 15:
        badge_color = "#d97706"
        badge_text = f"AVISO: VENCE EM {days_left} DIAS"
        alert_headline = f"Aviso de Vencimento Próximo ({days_left} dias)"
        intro_text = f"Lembramos que o documento abaixo vencerá em breve. Providencie a renovação junto aos órgãos competentes."
    else:
        badge_color = "#2563eb"
        badge_text = f"LEMBRETE: VENCE EM {days_left} DIAS"
        alert_headline = f"Lembrete Preventivo de Vencimento ({days_left} dias)"
        intro_text = f"Notificação preventiva de vencimento documental para acompanhamento e planejamento da renovação."

    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
        <style>
            body {{ font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; background-color: #f1f5f9; margin: 0; padding: 20px; }}
            .container {{ max-width: 620px; margin: 0 auto; background: #ffffff; border-radius: 8px; border: 1px solid #e2e8f0; overflow: hidden; box-shadow: 0 4px 6px rgba(0,0,0,0.05); }}
            .header {{ background-color: #0c4a6e; color: #ffffff; padding: 24px; text-align: center; }}
            .header h1 {{ margin: 0; font-size: 20px; font-weight: 700; letter-spacing: 0.5px; }}
            .header p {{ margin: 6px 0 0; font-size: 13px; color: #bae6fd; }}
            .content {{ padding: 24px 30px; color: #334155; line-height: 1.6; }}
            .badge {{ display: inline-block; padding: 6px 14px; border-radius: 20px; color: #ffffff; font-weight: 700; font-size: 12px; margin-bottom: 16px; background-color: {badge_color}; }}
            .box {{ background: #f8fafc; border-left: 4px solid {badge_color}; padding: 16px; margin: 18px 0; border-radius: 4px; }}
            .box table {{ width: 100%; border-collapse: collapse; }}
            .box td {{ padding: 6px 0; font-size: 14px; }}
            .box td.label {{ color: #64748b; font-weight: 600; width: 35%; }}
            .box td.value {{ color: #0f172a; font-weight: 500; }}
            .btn {{ display: inline-block; background-color: #0284c7; color: #ffffff !important; text-decoration: none; padding: 12px 26px; border-radius: 6px; font-weight: 600; font-size: 14px; margin: 20px 0; }}
            .footer {{ background-color: #f8fafc; border-top: 1px solid #e2e8f0; padding: 18px; text-align: center; font-size: 12px; color: #94a3b8; }}
        </style>
    </head>
    <body>
        <div class="container">
            <div class="header">
                <h1>HOSPITAL SANTO ANTÔNIO</h1>
                <p>Irmandade de Santo Antônio do Curvelo • A Nossa Santa Casa</p>
                <p style="font-size: 11px; margin-top: 3px;">Sistema Web de Qualificação e Gestão de Fornecedores</p>
            </div>
            <div class="content">
                <span class="badge">{badge_text}</span>
                <h2 style="margin-top: 0; color: #0f172a; font-size: 18px;">{alert_headline}</h2>
                <p>Prezados responsáveis pela empresa <strong>{safe_supplier}</strong>,</p>
                <p>{intro_text}</p>
                
                <div class="box">
                    <table>
                        <tr>
                            <td class="label">Documento:</td>
                            <td class="value"><strong>{safe_doc_title}</strong></td>
                        </tr>
                        <tr>
                            <td class="label">Tipo Normativo:</td>
                            <td class="value">{safe_doc_type}</td>
                        </tr>
                        <tr>
                            <td class="label">Data de Vencimento:</td>
                            <td class="value"><span style="color: {badge_color}; font-weight: 700;">{safe_data_venc}</span></td>
                        </tr>
                        <tr>
                            <td class="label">Situação:</td>
                            <td class="value">Prazo: {days_left} dia(s) para o termo final</td>
                        </tr>
                    </table>
                </div>

                <p>Para evitar a inativação ou a suspensão de compras e faturamento, envie a <strong>nova via comprobatória atualizada</strong> (em PDF, JPG ou PNG) por e-mail, <strong>antes do vencimento</strong>, para:</p>

                <p style="font-size: 14px; color: #334155; margin: 12px 0 0;">
                    • <strong>Setor de Compras:</strong> compras@hospitalsantoantonio.org.br<br>
                    • <strong>Setor de Farmácia</strong> (documentos sanitários e de medicamentos/gases): farmacia@hospitalsantoantonio.org.br
                </p>

                <p style="font-size: 13px; color: #64748b; margin-top: 25px;">
                    Informe no e-mail o nome da empresa (<strong>{safe_supplier}</strong>) e o documento atualizado (<strong>{safe_doc_title}</strong>). Se você já enviou a nova via, desconsidere este aviso.
                </p>    
            </div>
            <div class="footer">
                Hospital Santo Antônio — Pça. Dr. Márcio de Carvalho Lopes Filho, 501, Centro, Curvelo/MG<br>
                Telefones: (38) 3729-1350 / 3721-2111 | CNPJ: 19.989.904/0001-10<br>
                <em>Mensagem gerada automaticamente pelo Motor de Notificações (CRON Diário).</em>
            </div>
        </div>
    </body>
    </html>
    """

def _remetente(settings):
    """Monta (cabeçalho From, endereço de envelope) válidos.

    O campo `smtp_from` costuma conter só o nome de exibição
    ('Sistema de Fornecedores HSA'); sem endereço, o servidor rejeita com
    '553 Sender address rejected: not owned by user ...'. Nesse caso usamos a
    conta SMTP autenticada como endereço remetente (ela é dona do endereço)."""
    bruto = (settings['smtp_from'] or '').strip()
    usuario = (settings['smtp_user'] or '').strip()
    m = re.search(r"<([^>]+)>", bruto)
    if m:
        return bruto, m.group(1).strip()
    # "Nome email@x" sem colchetes: extrai o endereço e monta "Nome <email>"
    # (sem isso o endereço solto vira parte do nome de exibição e o cabeçalho
    # sai duplicado: "Nome email@x <email@x>").
    m_email = re.search(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", bruto)
    if m_email:
        email = m_email.group(0)
        nome = re.sub(r"\s+", " ", (bruto[:m_email.start()] + bruto[m_email.end():]).strip(" ,;"))
        return (f"{nome} <{email}>" if nome else email), email
    if '@' in usuario:
        return (f"{bruto} <{usuario}>" if bruto else usuario), usuario
    return (bruto or usuario), (bruto or usuario)


def _ativar_starttls(server) -> bool:
    """Faz STARTTLS somente se o servidor anunciou a extensão no EHLO.
    Servidores que não anunciam STARTTLS levantam
    'STARTTLS extension not supported by server' se forçarmos — nesse caso
    seguimos sem TLS (com aviso no log) em vez de abortar o envio."""
    try:
        server.ehlo()
    except Exception:
        pass
    if server.has_extn("starttls"):
        server.starttls(context=ssl.create_default_context())
        return True
    print("[SMTP Warning] Servidor SMTP não suporta STARTTLS; envio seguirá sem TLS.")
    return False


def _completar_cabecalhos(msg, remetente):
    """Adiciona Date e Message-ID, que o smtplib não cria sozinho.
    Filtros antispam podem recusar mensagens sem eles."""
    if 'Date' not in msg:
        msg['Date'] = formatdate(localtime=True)
    if 'Message-ID' not in msg:
        dominio = remetente.rsplit('@', 1)[-1] if '@' in remetente else None
        msg['Message-ID'] = make_msgid(domain=dominio)


def _enviar_smtp(s, msg, destinatario):
    """Conecta no servidor SMTP e envia a mensagem. Levanta exceção se falhar.
    Porta 465 usa SSL direto; as demais (587, 25) usam STARTTLS quando anunciado."""
    host = s['smtp_host']
    port = int(s['smtp_port'] or 587)
    if port == 465:
        server = smtplib.SMTP_SSL(host, port, timeout=15, context=ssl.create_default_context())
    else:
        server = smtplib.SMTP(host, port, timeout=15)
    with server:
        if port != 465:
            _ativar_starttls(server)
        if s['smtp_password']:
            server.login(s['smtp_user'], s['smtp_password'])
        header_from, envelope_from = _remetente(s)
        if 'From' in msg:
            msg.replace_header('From', header_from)
        else:
            msg['From'] = header_from
        _completar_cabecalhos(msg, envelope_from)
        server.sendmail(envelope_from, [destinatario], msg.as_string())


def smtp_habilitado(settings) -> bool:
    """True quando o envio real está ligado e há host/usuário configurados."""
    return bool(settings and settings['enable_live_smtp'] == 1
                and settings['smtp_host'] and settings['smtp_user'])


class SessaoSMTP:
    """Uma conexão SMTP reutilizada por todo um ciclo de notificações.

    Evita conectar/STARTTLS/login por e-mail. Se a abertura da sessão falhar,
    `enviar` retorna False imediatamente (falha rápida) em vez de pagar o
    timeout da conexão a cada destinatário. Com o SMTP desligado, `enviar`
    retorna True (modo simulado: a notificação é apenas registrada, como antes).
    """

    def __init__(self, settings):
        self.settings = settings
        self._server = None
        self.erro = None

    def __enter__(self):
        if not smtp_habilitado(self.settings):
            return self
        s = self.settings
        port = int(s['smtp_port'] or 587)
        try:
            server = (smtplib.SMTP_SSL(s['smtp_host'], port, timeout=15, context=ssl.create_default_context()) if port == 465
                      else smtplib.SMTP(s['smtp_host'], port, timeout=15))
            if port != 465:
                _ativar_starttls(server)
            if s['smtp_password']:
                server.login(s['smtp_user'], s['smtp_password'])
            self._server = server
        except Exception as e:
            self.erro = e
            self._server = None
            print(f"[SMTP] Falha ao abrir sessão ({s['smtp_host']}:{port}): {e}")
        return self

    def __exit__(self, exc_type, exc, tb):
        self.fechar()
        return False

    def fechar(self):
        if self._server is not None:
            try:
                self._server.quit()
            except Exception:
                pass
            try:
                self._server.close()
            except Exception:
                pass
            self._server = None

    def enviar(self, subject: str, recipient_email: str, body_html: str) -> bool:
        """Envia pela sessão aberta. False em qualquer falha (sessão encerrada)."""
        if not smtp_habilitado(self.settings):
            return True
        if self._server is None:
            return False
        header_from, envelope_from = _remetente(self.settings)
        msg = MIMEMultipart("alternative")
        msg['Subject'] = subject
        msg['From'] = header_from
        msg['To'] = recipient_email
        _completar_cabecalhos(msg, envelope_from)
        msg.attach(MIMEText(body_html, "html", "utf-8"))
        try:
            self._server.sendmail(envelope_from, [recipient_email], msg.as_string())
            return True
        except Exception as e:
            print(f"[SMTP Warning] Falha no envio para {recipient_email}: {e}")
            self.fechar()   # sessão degradada: próximos envios falham rápido
            return False


def send_test_email(to_email: str):
    """Envia um e-mail de teste com as configurações salvas. Retorna (ok, mensagem)."""
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT * FROM notification_settings LIMIT 1")
    s = cur.fetchone()
    conn.close()

    if not s or not s['smtp_host'] or not s['smtp_user']:
        return False, "Preencha o servidor SMTP e o usuário, salve e tente de novo."
    try:
        msg = MIMEMultipart("alternative")
        msg['Subject'] = "[HSA] Teste de envio de e-mail"
        msg['From'] = s['smtp_from'] or s['smtp_user']
        msg['To'] = to_email
        corpo = ("<p>Este é um e-mail de teste do Sistema de Fornecedores do Hospital Santo Antônio.</p>"
                 "<p>Se você recebeu esta mensagem, o envio de e-mails está funcionando.</p>")
        msg.attach(MIMEText(corpo, "html", "utf-8"))
        _enviar_smtp(s, msg, to_email)
        return True, f"E-mail de teste enviado para {to_email}."
    except smtplib.SMTPAuthenticationError:
        return False, "Falha de autenticação: usuário ou senha do SMTP incorretos."
    except Exception as e:
        return False, f"Falha no envio: {e}"

def send_notification(supplier_id: int, document_id: int, recipient_email: str, recipient_type: str,
                      subject: str, body_html: str, alert_type: str,
                      settings=None, sessao: SessaoSMTP = None) -> bool:
    """Dispatches email via SMTP if enabled, and registers it in notifications_log.

    `settings`/`sessao` são opcionais: o CRON em lote passa ambos para reutilizar
    a configuração já lida e a conexão SMTP aberta. Sem eles, o comportamento é o
    original (lê settings e conecta por envio)."""
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        if settings is None:
            cur.execute("SELECT * FROM notification_settings LIMIT 1")
            settings = cur.fetchone()

        if sessao is not None:
            success = sessao.enviar(subject, recipient_email, body_html)
        elif smtp_habilitado(settings):
            try:
                msg = MIMEMultipart("alternative")
                msg['Subject'] = subject
                msg['From'] = settings['smtp_from'] or settings['smtp_user']
                msg['To'] = recipient_email
                msg.attach(MIMEText(body_html, "html", "utf-8"))
                _enviar_smtp(settings, msg, recipient_email)
                success = True
            except Exception as e:
                print(f"[SMTP Warning] Falha no envio para {recipient_email}: {e}")
                success = False
        else:
            success = True

        # Always log notification into database for full auditability
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cur.execute("""
            INSERT INTO notifications_log (
                supplier_id, document_id, recipient_email, recipient_type,
                subject, body_html, alert_type, status, sent_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (supplier_id, document_id, recipient_email, recipient_type,
              subject, body_html, alert_type, 'enviado' if success else 'falha', now))
        conn.commit()
        return success
    finally:
        conn.close()
