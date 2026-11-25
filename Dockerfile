# HausPilot Controller image. python:3.12-slim and the uv image are multi-arch, so the same
# file builds for the Raspberry Pi 5 (linux/arm64) and for x86-64 laptops:
#   docker buildx build --platform linux/arm64 -t hauspilot-controller .
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml README.md alembic.ini ./
COPY uv.lock* ./
COPY src ./src
COPY migrations ./migrations
RUN uv sync --no-dev
ENV PATH="/app/.venv/bin:$PATH"

# SQLite lives on a volume: mount it on the SSD (controller_data in compose.yaml).
VOLUME /app/data
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health/live', timeout=3)"

# Migrations run before the server starts (PDF 4.3, startup step 2).
CMD ["sh", "-c", "alembic upgrade head && uvicorn hauspilot_controller.main:app --host 0.0.0.0 --port 8000"]
