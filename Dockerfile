FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY . .
RUN uv sync --frozen --no-dev

FROM python:3.12-slim
RUN useradd --create-home --uid 10001 app
WORKDIR /app
# Runtime state (SQLite, traces) goes to /app/var; mount a volume there to keep it.
RUN mkdir -p /app/var && chown app:app /app/var
COPY --from=build --chown=app:app /app /app
ENV PATH="/app/.venv/bin:${PATH}" PYTHONUNBUFFERED=1
USER app
ENTRYPOINT ["lead-research"]
CMD ["--help"]
