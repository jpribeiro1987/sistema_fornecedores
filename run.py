"""
Main entry point for Hospital Santo Antônio - Sistema de Gestão de Fornecedores
Launches the background CRON daemon and the HTTP Server.
"""
import sys
import os
import signal
import threading
import time
from http.server import ThreadingHTTPServer

# Ensure project root is in sys.path
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from app.database import init_db
from app.cron import CronDaemon
from app.server import HSAHandler


def _parse_ports() -> list:
    raw = os.environ.get("HSA_PORTS", "8800")
    ports = []
    for item in raw.split(","):
        item = item.strip()
        if item.isdigit():
            ports.append(int(item))
    return ports or [8800]


def run_server(port: int, active_servers: list, lock: threading.Lock):
    try:
        server_address = ('0.0.0.0', port)
        httpd = ThreadingHTTPServer(server_address, HSAHandler)
        with lock:
            active_servers.append(httpd)
        print(f"  -> Servidor Web ativo e operando em: http://localhost:{port}", flush=True)
        httpd.serve_forever()
    except OSError as e:
        print(f"  -> Porta {port} indisponível ({e}).", flush=True)


def main():
    print("=" * 70, flush=True)
    print(" HOSPITAL SANTO ANTÔNIO - A NOSSA SANTA CASA (CURVELO/MG)", flush=True)
    print(" Plataforma Web de Qualificação e Gestão de Fornecedores", flush=True)
    print(" Referência: Ofício Nº 045/2026/TI/HSA", flush=True)
    print("=" * 70, flush=True)

    # 1. Initialize DB and Seed Data
    print("[1/3] Verificando e inicializando banco de dados SQLite...", flush=True)
    init_db()

    # 2. Start Automated CRON Daemon
    print("[2/3] Iniciando Motor de Notificações e Monitoramento de Prazos (CRON)...", flush=True)
    cron_daemon = CronDaemon(interval_seconds=86400)  # Runs daily
    cron_daemon.start()

    # 3. Start Web Server on configured ports (default: 8800)
    print("[3/3] Iniciando Servidores Web:", flush=True)
    active_servers = []
    servers_lock = threading.Lock()
    for port in _parse_ports():
        t = threading.Thread(target=run_server, args=(port, active_servers, servers_lock), daemon=True)
        t.start()

    time.sleep(0.5)
    print("-" * 70, flush=True)
    print("ACESSO ADMINISTRATIVO INICIAL (VERSÃO LIMPA):", flush=True)
    print("  • Administrador TI:  admin  (senha inicial com o responsável de TI)", flush=True)
    print("  * Utilize a aba 'Gestão de Usuários' no painel para cadastrar", flush=True)
    print("    os membros da equipe (Farmacêutica RT, Setor de Compras, etc.)", flush=True)
    print("-" * 70, flush=True)
    print("Pressione Ctrl+C para encerrar o servidor.", flush=True)
    print("=" * 70, flush=True)

    stop_event = threading.Event()

    def _handle_signal(signum, frame):
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    try:
        while not stop_event.is_set():
            stop_event.wait(timeout=1.0)
    except KeyboardInterrupt:
        pass
    finally:
        print("\nEncerrando servidor e serviços em segundo plano...", flush=True)
        cron_daemon.stop()
        with servers_lock:
            for httpd in active_servers:
                try:
                    httpd.shutdown()
                    httpd.server_close()
                except Exception:
                    pass
        print("Serviço encerrado.", flush=True)


if __name__ == "__main__":
    main()
