FROM python:3.12-slim

WORKDIR /src/

COPY requirements-worker.txt .

RUN apt-get update && apt-get install -y --no-install-recommends tzdata ca-certificates git \
    && ln -sf /usr/share/zoneinfo/America/Santiago /etc/localtime \
    && pip install --no-cache-dir -r requirements-worker.txt \
    && apt-get purge -y git \
    && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*

COPY src/ .

RUN useradd --system --no-create-home mail-worker
USER mail-worker

HEALTHCHECK --interval=60s --timeout=30s --start-period=30s --retries=5 \
    CMD celery -A servicio_mail.worker inspect ping -d "mail@$(hostname)" || exit 1

# Forma exec: Celery queda como PID 1 y recibe el SIGTERM, así termina los envíos en curso.
CMD ["celery", "-A", "servicio_mail.worker", "worker", "-n", "mail@%h", "--loglevel=info"]
