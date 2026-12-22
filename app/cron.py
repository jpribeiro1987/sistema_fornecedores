"""
CRON and Automated Verification Engine for Hospital Santo Antônio
Monitors document expiration deadlines, sends alerts, updates supplier compliance statuses,
triggers weekly automated database backups and archives expired audit logs.
"""
import csv
import json
import os
import shutil
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from app.database import get_db_connection, backup_completo, BASE_DIR, DB_PATH
from app.email_service import build_alert_email_html, SessaoSMTP

BACKUP_DIR = os.environ.get("HSA_BACKUPS_DIR") or os.path.join(BASE_DIR, "backups")

MANTER_BACKUPS_SEMANAIS = 4   # quantos backups semanais manter
DIA_BACKUP_SEMANAL = 4        # 0=segunda, 1=terça, 2=quarta, 3=quinta, 4=sexta

def limpar_backups_antigos(cur, manter: int = MANTER_BACKUPS_SEMANAIS) -> int:
    """Apaga backups semanais além dos 'manter' mais recentes.
    Backups manuais nunca são tocados. Retorna quantos foram removidos."""
    cur.execute("""
        SELECT id, filename FROM backups
        WHERE type = 'semanal_cron'
        ORDER BY id DESC
    """)
    antigos = cur.fetchall()[manter:]
    removidos = 0
    for b in antigos:
        caminho = os.path.join(BACKUP_DIR, b['filename'])
        try:
            if os.path.exists(caminho):
                os.remove(caminho)
            cur.execute("DELETE FROM backups WHERE id = ?", (b['id'],))
            removidos += 1
        except Exception as e:
            print(f"[Backup Cleanup Error] {b['filename']}: {e}")
    return removidos


def executar_backup_semanal(forcar: bool = False):
    """Faz o backup semanal (banco + uploads) se for dia de backup.
    Roda na sexta-feira, uma vez por dia. Se o servidor ficou desligado na sexta
    e o último backup já tem 7 dias ou mais, faz assim que o servidor voltar.
    Retorna o nome do arquivo criado, ou None se não era hora / se falhou."""
    agora = datetime.now()
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT created_at FROM backups WHERE type = 'semanal_cron' ORDER BY id DESC LIMIT 1")
        ultimo = cur.fetchone()

        if not forcar and ultimo:
            ultimo_dt = datetime.strptime(ultimo['created_at'], "%Y-%m-%d %H:%M:%S")
            eh_dia = agora.weekday() == DIA_BACKUP_SEMANAL and ultimo_dt.date() != agora.date()
            atrasado = (agora - ultimo_dt).days >= 7
            if not (eh_dia or atrasado):
                return None
        # sem nenhum backup semanal anterior: faz o primeiro agora

        os.makedirs(BACKUP_DIR, exist_ok=True)
        filename = f"hsa_backup_semanal_{agora.strftime('%Y%m%d_%H%M%S')}.zip"
        dest = os.path.join(BACKUP_DIR, filename)
        backup_completo(dest)
        size = os.path.getsize(dest)
        now_str = agora.strftime("%Y-%m-%d %H:%M:%S")

        cur.execute("""
            INSERT INTO backups (filename, size_bytes, type, created_at)
            VALUES (?, ?, 'semanal_cron', ?)
        """, (filename, size, now_str))
        backup_id = cur.lastrowid
        removidos = limpar_backups_antigos(cur)
        cur.execute("""
            INSERT INTO audit_logs (user_id, user_name, action, details, ip_address, created_at,
                                    category, entity_type, entity_id, metadata)
            VALUES (1, 'CRON Semanal Automatizado', 'BACKUP_SEMANAL', ?, '127.0.0.1', ?, 'backup', 'backup', ?, ?)
        """, (f"Backup semanal criado: {filename}. Backups antigos removidos: {removidos}.", now_str,
              backup_id, json.dumps({"filename": filename, "removidos": removidos}, ensure_ascii=False)))
        conn.commit()
        return filename
    except Exception as e:
        print(f"[Backup Semanal Erro]: {e}")
        return None
    finally:
        conn.close()

# Retenção da auditoria: ações temporárias são arquivadas em CSV (pasta backups/)
# e só então apagadas do banco. As demais ações são permanentes.
# IMPORTANTE: os prazos aqui precisam espelhar a trigger audit_logs_sem_delete
# em database.py, que só permite apagar registros fora desta retenção.
RETENCAO_AUDITORIA_DIAS = {
    "LOGIN": 180,
    "LOGOUT": 180,
    "CRON_MONITORAMENTO": 180,
    "BACKUP_SEMANAL": 365,
}
ACOES_LOG_TEMPORARIAS = tuple(RETENCAO_AUDITORIA_DIAS.keys())


def arquivar_logs_expirados(cur, diretorio: str = None) -> int:
    """Arquiva (CSV em backups/audit_arquivo_*.csv) e remove os logs temporários
    vencidos conforme RETENCAO_AUDITORIA_DIAS. Retorna quantos foram arquivados.
    O commit fica a cargo de quem chamou."""
    diretorio = diretorio or BACKUP_DIR
    condicoes = " OR ".join(
        "(action = ? AND created_at < datetime('now', 'localtime', ?))"
        for _ in RETENCAO_AUDITORIA_DIAS)
    params = []
    for acao, dias in RETENCAO_AUDITORIA_DIAS.items():
        params.extend([acao, f"-{dias} days"])
    cur.execute(f"SELECT * FROM audit_logs WHERE {condicoes} ORDER BY id", params)
    expirados = [dict(r) for r in cur.fetchall()]
    if not expirados:
        return 0

    os.makedirs(diretorio, exist_ok=True)
    caminho = os.path.join(
        diretorio, f"audit_arquivo_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv")
    with open(caminho, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["id", "user_id", "user_name", "action", "category", "entity_type",
                    "entity_id", "details", "metadata", "ip_address", "created_at"])
        for r in expirados:
            w.writerow([r.get(c) for c in
                        ["id", "user_id", "user_name", "action", "category", "entity_type",
                         "entity_id", "details", "metadata", "ip_address", "created_at"]])
    cur.execute(f"DELETE FROM audit_logs WHERE {condicoes}", params)
    return len(expirados)


def limpar_logs_temporarios(cur) -> int:
    """Nome legado mantido por compatibilidade: agora arquiva antes de apagar."""
    return arquivar_logs_expirados(cur)

_CRON_LOCK = threading.Lock()


def _rodar_ciclo_com_lock(is_manual: bool, triggered_by_user: str) -> dict:
    try:
        return _executar_ciclo(is_manual=is_manual, triggered_by_user=triggered_by_user)
    except Exception as e:
        print(f"[CRON HSA Erro] execução falhou: {e}")
        return {"status": "error", "message": f"Falha no ciclo CRON: {e}"}
    finally:
        _CRON_LOCK.release()


def run_cron_cycle(is_manual: bool = False, triggered_by_user: str = "CRON Diário Automatizado") -> dict:
    """Executa um ciclo CRON de forma bloqueante.

    Se outro ciclo (automático ou manual) já estiver rodando, retorna
    imediatamente com status 'already_running' sem executar — isso evita
    envios duplicados quando o disparo manual coincide com a rotina."""
    if not _CRON_LOCK.acquire(blocking=False):
        return {"status": "already_running",
                "message": "Um ciclo CRON já está em execução no momento."}
    return _rodar_ciclo_com_lock(is_manual, triggered_by_user)


def iniciar_cron_manual(triggered_by_user: str) -> str:
    """Dispara o ciclo manual em thread separada (não bloqueia a requisição HTTP).
    Retorna 'iniciado' ou 'ja_em_execucao'."""
    if not _CRON_LOCK.acquire(blocking=False):
        return "ja_em_execucao"
    t = threading.Thread(target=_rodar_ciclo_com_lock,
                         kwargs={"is_manual": True, "triggered_by_user": triggered_by_user},
                         daemon=True)
    t.start()
    return "iniciado"


def _executar_ciclo(is_manual: bool = False, triggered_by_user: str = "CRON Diário Automatizado") -> dict:
    """Ciclo em 3 fases: (1) leitura curta com filtros no SQL; (2) envios de e-mail
    com conexão SMTP única e SEM conexão de banco aberta; (3) transação curta de
    escrita (log de notificações em lote, status, auditoria, arquivamento)."""
    inicio = time.perf_counter()
    today = datetime.now().date()
    today_str = today.strftime("%Y-%m-%d")
    tomorrow_str = (today + timedelta(days=1)).strftime("%Y-%m-%d")
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # ---------- Fase 1: leitura (filtros e agregações no SQL) ----------
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM notification_settings LIMIT 1")
        settings_row = cur.fetchone()
        if not settings_row:
            return {"status": "error", "message": "Configurações de notificação não encontradas."}
        settings = dict(settings_row)

        d1 = settings['days_before_1'] or 30
        d2 = settings['days_before_2'] or 15
        d3 = settings['days_before_3'] or 7
        alert_brackets = {d1: f"{d1}_dias", d2: f"{d2}_dias", d3: f"{d3}_dias", 0: "vence_hoje"}
        datas_alerta = sorted({today_str,
                                 (today + timedelta(days=d1)).strftime("%Y-%m-%d"),
                                 (today + timedelta(days=d2)).strftime("%Y-%m-%d"),
                                 (today + timedelta(days=d3)).strftime("%Y-%m-%d")})

        # Apenas documentos vencidos ou vencendo nas faixas de alerta.
        cur.execute(f"""
            SELECT d.id AS doc_id, d.title AS doc_title, d.data_vencimento,
                   dt.name AS doc_type_name,
                   s.id AS supplier_id, s.razao_social, s.email AS supplier_email, s.categoria,
                   CAST(julianday(d.data_vencimento) - julianday(?) AS INTEGER) AS days_left
            FROM documents d
            JOIN suppliers s ON d.supplier_id = s.id
            JOIN document_types dt ON d.doc_type_code = dt.code
            WHERE s.status != 'inativo'
              AND (d.data_vencimento < ? OR d.data_vencimento IN ({','.join('?' * len(datas_alerta))}))
            ORDER BY d.data_vencimento ASC, d.id ASC
        """, (today_str, today_str, *datas_alerta))
        alert_docs = [dict(r) for r in cur.fetchall()]

        total_documents = cur.execute("SELECT COUNT(*) AS n FROM documents").fetchone()['n']

        # Situação desejada por fornecedor, calculada em agregação (sem varrer docs).
        cur.execute("""
            SELECT s.id AS supplier_id, s.status AS status,
                   COUNT(d.id) AS total,
                   COALESCE(SUM(CASE WHEN d.data_vencimento < ? THEN 1 ELSE 0 END), 0) AS vencidos
            FROM suppliers s
            LEFT JOIN documents d ON d.supplier_id = s.id
            GROUP BY s.id, s.status
        """, (today_str,))
        grupos_status = {}
        for r in cur.fetchall():
            if r['status'] in ('inativo', 'pendente'):
                continue
            novo = 'irregular' if r['total'] == 0 or r['vencidos'] > 0 else 'regular'
            if novo != r['status']:
                grupos_status.setdefault(novo, []).append(r['supplier_id'])

        # Deduplicação em lote: alertas confirmados hoje (somente 'enviado';
        # falhas de SMTP podem ser tentadas de novo num próximo ciclo).
        cur.execute("""
            SELECT document_id, alert_type FROM notifications_log
            WHERE sent_at >= ? AND sent_at < ? AND status = 'enviado'
        """, (today_str + " 00:00:00", tomorrow_str + " 00:00:00"))
        enviados_hoje = {(r['document_id'], r['alert_type']) for r in cur.fetchall()}
    finally:
        conn.close()

    compras_email = (settings['notify_compras_email'] or "").strip()
    farmacia_email = (settings['notify_farmacia_email'] or "").strip()

    # ---------- Fase 2: envios (rede, sem transação de banco aberta) ----------
    alerts_sent = 0
    smtp_falhas = 0
    erros = 0
    pendentes = []
    with SessaoSMTP(settings) as sessao:
        for doc in alert_docs:
            try:
                days_left = doc['days_left']
                if days_left is None:
                    erros += 1
                    continue
                alert_type = alert_brackets.get(days_left, "vencido" if days_left < 0 else None)
                if not alert_type:
                    continue
                chave = (doc['doc_id'], alert_type)
                if chave in enviados_hoje:
                    continue

                html_body = build_alert_email_html(
                    doc['razao_social'], doc['doc_title'], doc['doc_type_name'],
                    doc['data_vencimento'], days_left, alert_type)
                destinatarios = []
                vistos_email = set()
                if compras_email:
                    destinatarios.append(
                        (compras_email, "compras",
                         f"[Compras HSA] Monitoramento de Documento: {doc['doc_title']} - {doc['razao_social']}"))
                    vistos_email.add(compras_email.lower())
                if farmacia_email and farmacia_email.lower() not in vistos_email:
                    destinatarios.append(
                        (farmacia_email, "farmacia",
                         f"[Farmácia RT HSA] Regularidade Sanitária: {doc['doc_title']} - {doc['razao_social']}"))

                for email_dest, tipo_dest, subject in destinatarios:
                    ok = sessao.enviar(subject, email_dest, html_body)
                    if ok:
                        alerts_sent += 1
                        enviados_hoje.add(chave)
                    else:
                        smtp_falhas += 1
                    pendentes.append((doc['supplier_id'], doc['doc_id'], email_dest, tipo_dest,
                                      subject, html_body, alert_type,
                                      'enviado' if ok else 'falha',
                                      datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
            except Exception as e:
                erros += 1
                print(f"[CRON HSA Erro] documento {doc.get('doc_id')}: {e}")

    # ---------- Fase 3: escrita em transação curta ----------
    status_changes = 0
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        if pendentes:
            cur.executemany("""
                INSERT INTO notifications_log (
                    supplier_id, document_id, recipient_email, recipient_type,
                    subject, body_html, alert_type, status, sent_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, pendentes)

        # Status: um UPDATE por grupo, somente linhas realmente alteradas.
        for novo_status, ids in grupos_status.items():
            cur.execute(f"""
                UPDATE suppliers SET status = ?, updated_at = ?
                WHERE id IN ({','.join('?' * len(ids))})
                  AND status != ? AND status NOT IN ('inativo', 'pendente')
            """, (novo_status, now_str, *ids, novo_status))
            status_changes += cur.rowcount

        cur.execute("UPDATE notification_settings SET last_cron_run = ? WHERE id = ?",
                    (now_str, settings['id']))

        duracao_ms = int((time.perf_counter() - inicio) * 1000)
        audit_desc = (
            f"Execução do Motor de Notificações ({'Manual' if is_manual else 'Rotina CRON'}). "
            f"Varredura em {total_documents} documento(s), {len(alert_docs)} em alerta. "
            f"{alerts_sent} alerta(s) enviado(s), {smtp_falhas} falha(s) de SMTP, {erros} erro(s), "
            f"{status_changes} status alterado(s). Duração: {duracao_ms} ms."
        )
        # Ciclo automático sem alertas/mudanças/falhas não gera log (execuções
        # manuais sempre são registradas).
        if is_manual or alerts_sent > 0 or smtp_falhas > 0 or erros > 0 or status_changes > 0:
            cur.execute("""
                INSERT INTO audit_logs (user_id, user_name, action, details, ip_address, created_at,
                                        category, entity_type, metadata)
                VALUES (?, ?, ?, ?, ?, ?, 'sistema', 'cron', ?)
            """, (1, triggered_by_user, "CRON_MONITORAMENTO", audit_desc, "127.0.0.1", now_str,
                  json.dumps({"documentos_verificados": total_documents,
                              "documentos_em_alerta": len(alert_docs),
                              "alertas_enviados": alerts_sent, "smtp_falhas": smtp_falhas,
                              "erros": erros, "status_alterados": status_changes,
                              "duracao_ms": duracao_ms, "manual": is_manual}, ensure_ascii=False)))
        arquivar_logs_expirados(cur)
        conn.commit()
    finally:
        conn.close()

    duracao_ms = int((time.perf_counter() - inicio) * 1000)
    mensagem = (f"Ciclo concluído com sucesso. {alerts_sent} alertas processados "
                f"em {duracao_ms} ms.")
    if smtp_falhas:
        mensagem += f" Falhas de SMTP: {smtp_falhas}."
    if erros:
        mensagem += f" Erros: {erros}."
    return {
        "status": "success",
        "last_run": now_str,
        "total_documents_checked": total_documents,
        "documents_in_alert": len(alert_docs),
        "alerts_dispatched": alerts_sent,
        "smtp_failures": smtp_falhas,
        "errors": erros,
        "status_changes": status_changes,
        "duration_ms": duracao_ms,
        "backup_created": None,
        "message": mensagem,
    }


class CronDaemon(threading.Thread):
    """Background thread running daily verification cycle every 24 hours."""
    def __init__(self, interval_seconds: int = 86400):
        super().__init__(daemon=True)
        self.interval = interval_seconds
        self.running = True

    def run(self):
        # Initial wait to let server start smoothly
        time.sleep(10)
        while self.running:
            try:
                print(f"[CRON HSA] Iniciando ciclo diário às {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}...")
                result = run_cron_cycle(is_manual=False)
                print(f"[CRON HSA] Concluído: {result['message']}")
                bk = executar_backup_semanal()
                if bk:
                    print(f"[CRON HSA] Backup semanal criado: {bk}")
            except Exception as e:
                print(f"[CRON HSA Erro]: {e}")
            
            # Sleep in 5-second intervals so thread can cleanly terminate
            for _ in range(int(self.interval / 5)):
                if not self.running:
                    break
                time.sleep(5)

    def stop(self):
        self.running = False
