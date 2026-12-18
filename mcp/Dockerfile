# claw-mcp-base:local — the image every local MCP server runs in.
# mcp-proxy starts the server's stdio command and serves it over HTTP (streamable HTTP + SSE).
# It has the launchers MCP READMEs use: npx (Node 22), uvx/uv (Python), git, and the Docker CLI
# (for servers run as `docker run -i ...`; those also need "container": {"dockerSocket": true}).
FROM node:22-bookworm-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv git ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/
COPY --from=docker:cli /usr/local/bin/docker /usr/local/bin/docker

# mcp-proxy, installed system-wide so whatever user the container runs as can start it
ENV UV_TOOL_DIR=/opt/uv-tools UV_TOOL_BIN_DIR=/usr/local/bin UV_PYTHON_INSTALL_DIR=/opt/uv-python
RUN uv tool install mcp-proxy && chmod -R a+rX /opt/uv-tools /opt/uv-python 2>/dev/null; mcp-proxy --version

# Runs as your user (set by ./claw). Home and download caches are mounted from ./data/mcp,
# so packages are downloaded once and survive rebuilds.
ENV HOME=/home/mcp \
    XDG_CACHE_HOME=/cache \
    npm_config_cache=/cache/npm \
    npm_config_update_notifier=false \
    UV_CACHE_DIR=/cache/uv \
    UV_PYTHON_INSTALL_DIR=/cache/uv-python \
    UV_TOOL_DIR=/home/mcp/.uv-tools \
    UV_TOOL_BIN_DIR=/home/mcp/.local/bin \
    PATH=/home/mcp/.local/bin:$PATH
RUN mkdir -p /home/mcp /cache /workspace && chmod 1777 /home/mcp /cache /workspace
WORKDIR /workspace
