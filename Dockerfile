FROM python:3.15-slim@sha256:614f36057c9e5cc2d5e0f537d9e6986170e27bc010d05aefe969ab3e11da9f5f AS build
COPY --from=ghcr.io/astral-sh/uv:0.11@sha256:77280f2f771df71f90786c314fe1bbc1e023feac652969bbf139c280babf2eb7 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY . .
RUN uv sync --frozen --no-dev

FROM python:3.15-slim@sha256:614f36057c9e5cc2d5e0f537d9e6986170e27bc010d05aefe969ab3e11da9f5f
RUN useradd --create-home --uid 10001 app
WORKDIR /app
# Runtime state (SQLite, traces) goes to /app/var; mount a volume there to keep it.
RUN mkdir -p /app/var && chown app:app /app/var
COPY --from=build --chown=app:app /app /app
ENV PATH="/app/.venv/bin:${PATH}" PYTHONUNBUFFERED=1
USER app
ENTRYPOINT ["lead-research"]
CMD ["--help"]
