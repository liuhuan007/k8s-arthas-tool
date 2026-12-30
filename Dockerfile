FROM python:3.11-slim

WORKDIR /app

ARG INSTALL_AGENTSCOPE=false
# Pinned so image builds are reproducible; bump deliberately and re-run release gates.
ARG KUBECTL_VERSION=v1.36.3

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && curl -fsSLo /usr/local/bin/kubectl "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/amd64/kubectl" \
    && curl -fsSLo /tmp/kubectl.sha512 "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/amd64/kubectl.sha512" \
    && echo "$(cat /tmp/kubectl.sha512)  /usr/local/bin/kubectl" | sha512sum -c - \
    && rm -f /tmp/kubectl.sha512 \
    && chmod 0755 /usr/local/bin/kubectl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements-lock.txt requirements-agentscope.txt ./
RUN python -m pip install --no-cache-dir -r requirements-lock.txt \
    && if [ "$INSTALL_AGENTSCOPE" = "true" ]; then \
         python -m pip install --no-cache-dir -r requirements-agentscope.txt; \
       fi

COPY server.py rbac.yaml llms.txt ./
COPY api ./api
COPY models ./models
COPY services ./services
COPY backend ./backend
COPY static ./static
COPY tools ./tools
COPY data/config ./data/config

RUN addgroup --system --gid 10001 arthas \
    && adduser --system --uid 10001 --ingroup arthas --home /app arthas \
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

USER 10001:10001
EXPOSE 5005

HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=5 \
    CMD curl -fsS http://localhost:5005/api/health >/dev/null || exit 1

CMD ["python", "server.py", "--host", "0.0.0.0", "--port", "5005"]
