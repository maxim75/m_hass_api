FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy

# Dependencies first, so that code changes don't reinstall them
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --extra mcp --no-install-project

COPY m_hass_api ./m_hass_api
RUN uv sync --locked --no-dev --extra mcp --no-editable

RUN useradd --system --no-create-home app
USER app

ENV PATH="/app/.venv/bin:$PATH"
EXPOSE 8690
CMD ["m-hass-api-mcp", "--http", "--host", "0.0.0.0", "--port", "8690"]
