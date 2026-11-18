FROM python:3.11-slim-bookworm
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 UV_PROJECT_ENVIRONMENT=/opt/proxy
ARG UV_VERSION=0.12.7
RUN pip install --no-cache-dir "uv==$UV_VERSION"
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project
COPY llmwiki_mcp_proxy ./llmwiki_mcp_proxy
USER 65532:65532
ENTRYPOINT ["/opt/proxy/bin/python", "-m", "llmwiki_mcp_proxy"]
