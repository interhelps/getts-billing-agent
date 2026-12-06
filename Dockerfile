FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1
WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
COPY prompts ./prompts
COPY tenants ./tenants
COPY data/seed ./data/seed
RUN uv sync --frozen --no-dev

# Writable data (SQLite, sandboxes) lives apart from the code and seed files, so a mounted
# disk never hides data/seed.
RUN useradd --create-home --uid 10001 app && mkdir -p /var/data && chown -R app /var/data
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

ENV DATABASE_PATH=/var/data/billing.sqlite3
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz')"
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["/app/.venv/bin/uvicorn", "billing_agent.main:app_factory", "--factory", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
