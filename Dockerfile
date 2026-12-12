# syntax=docker/dockerfile:1
FROM node:22-bookworm-slim AS web-build
WORKDIR /app/web
COPY web/package*.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN npm run build

FROM caddy:2-alpine AS web
COPY deploy/docker/Caddyfile /etc/caddy/Caddyfile
COPY --from=web-build /app/web/dist/ /srv/
RUN caddy validate --config /etc/caddy/Caddyfile

FROM python:3.12-slim-bookworm AS python-runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/src \
    OMP_THREAD_LIMIT=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
WORKDIR /app
RUN useradd -u 10001 --create-home app

FROM python-runtime AS ocr
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-chi-sim tesseract-ocr-eng \
    && apt-get clean && tesseract --list-langs | grep -qx chi_sim
RUN pip install --no-cache-dir pillow==13.0.0 fastapi==0.162.0 uvicorn==0.54.0
COPY src/solaire/agent_layer/ocr*.py src/solaire/agent_layer/
COPY src/solaire/web/extension_preferences.py src/solaire/web/extension_registry.py src/solaire/web/recent_projects.py src/solaire/web/
ENV EH_OCR_LOW_MEMORY=1
USER app
RUN python -c "import solaire.agent_layer.ocr_worker"
CMD ["python","-m","uvicorn","solaire.agent_layer.ocr_worker:app","--host","0.0.0.0","--port","8100","--no-access-log"]

FROM python-runtime AS api
COPY --from=ghcr.io/astral-sh/uv:0.9.30 /uv /usr/local/bin/uv
RUN apt-get update && apt-get install -y --no-install-recommends libxrender1 libxext6 libglib2.0-0 \
    libcairo2 libgomp1 fonts-noto-cjk ca-certificates && apt-get clean
COPY pyproject.toml uv.lock LICENSE README.md ./
RUN uv sync --frozen --no-dev --no-install-project --extra primebrush-pdf --no-cache \
    && uv pip install --no-cache 'PyMySQL[rsa]==1.1.2'
ENV PATH="/app/.venv/bin:${PATH}"
COPY src/solaire/ src/solaire/
RUN install -d -o app -g app /data /data/workspace /data/config
USER app
RUN python -c "import solaire.web.app"
CMD ["python","-m","uvicorn","solaire.web.app:app","--host","0.0.0.0","--port","8000","--timeout-keep-alive","30","--no-access-log"]
