# Example custom image for an MCP server that needs more than "apt" can give it.
# Use it with:  "container": { "dockerfile": "example.Dockerfile" }
FROM claw-mcp-base:local
USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential \
 && rm -rf /var/lib/apt/lists/*
