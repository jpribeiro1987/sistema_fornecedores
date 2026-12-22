# syntax=docker/dockerfile:1
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=America/Sao_Paulo \
    HSA_DB_PATH=/data/hsa_fornecedores.db \
    HSA_UPLOADS_DIR=/data/uploads \
    HSA_BACKUPS_DIR=/data/backups \
    HSA_PORTS=8800

WORKDIR /app

# Instala tzdata para respeitar o fuso America/Sao_Paulo (CRON, auditoria e PDFs)
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

# Instala dependências Python primeiro para aproveitar cache de camadas
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copia código da aplicação
COPY app/ ./app/
COPY run.py ./

# Cria usuário não-root e diretórios persistentes
RUN useradd --create-home --shell /bin/bash appuser \
    && mkdir -p /data/uploads /data/backups \
    && chown -R appuser:appuser /app /data

USER appuser

VOLUME ["/data"]

EXPOSE 8800

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8800/api/auth/me', timeout=4)" || exit 1

CMD ["python", "run.py"]
