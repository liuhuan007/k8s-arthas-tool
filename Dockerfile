FROM python:3.11-slim

WORKDIR /app

ARG INSTALL_AGENTSCOPE=false

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && curl -fsSLo /usr/local/bin/kubectl "https://dl.k8s.io/release/$(curl -fsSL https://dl.k8s.io/release/stable.txt)/bin/linux/amd64/kubectl" \
    && chmod 0755 /usr/local/bin/kubectl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt requirements-agentscope.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt \
    && if [ "$INSTALL_AGENTSCOPE" = "true" ]; then \
         python -m pip install --no-cache-dir -r requirements-agentscope.txt; \
       fi

COPY server.py rbac.yaml ./
COPY api ./api
COPY models ./models
COPY services ./services
COPY backend ./backend
COPY static ./static
COPY tools ./tools
COPY data/config ./data/config

RUN addgroup --system arthas \
    && adduser --system --ingroup arthas --home /app arthas \
    && mkdir -p /app/data/db /app/data/profiler \
    && chown -R arthas:arthas /app/data

ENV ARTHAS_HOST=0.0.0.0 \
    ARTHAS_PORT=5005 \
    DB_FILE=/app/data/db/arthas.db \
    OUTPUT_DIR=/app/data/profiler \
    CONFIG_DIR=/app/data/config \
    AGENT_ROLE_RUNTIME=builtin \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

USER arthas
EXPOSE 5005

HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=5 \
    CMD curl -fsS http://localhost:5005/api/health >/dev/null || exit 1

CMD ["python", "server.py", "--host", "0.0.0.0", "--port", "5005"]
