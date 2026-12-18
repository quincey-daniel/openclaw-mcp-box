# openclaw-mcp-box

[OpenClaw](https://docs.openclaw.ai) in Docker, wired up to **any MCP server you give it**. Each local
MCP server runs in its own container. One command sets it all up, and it works the same on any
machine with Docker.

```bash
git clone https://github.com/quincey-daniel/openclaw-mcp-box && cd openclaw-mcp-box
./claw up
```

The first `./claw up` asks for your model and API key (OpenRouter by default) and writes them to
`.env`. Then it builds the MCP runner image, starts each server in `mcp.json`, runs OpenClaw's
onboarding without prompts, connects OpenClaw to every server and starts the gateway. Open the
Control UI with the link from `./claw dashboard`.

You need Docker with Compose v2.24+, `python3`, `curl` and `bash` (all standard on Linux Mint and Ubuntu).

## Adding MCP servers

There are three ways to add one. All of them edit `mcp.json` and apply the change right away (add `--no-apply` to
only edit the file).

**Paste the snippet from the server's README.** Most READMEs show a JSON block for Claude Desktop,
Cursor or VS Code. Any of those shapes works, with or without the outer braces, and comments are fine:

```bash
./claw import            # paste, then Ctrl-D
./claw import snippet.json
```

**From the command line:**

```bash
# local servers: everything after -- is the command
./claw add fetch -- uvx mcp-server-fetch
./claw add github -e 'GITHUB_PERSONAL_ACCESS_TOKEN=${GITHUB_TOKEN}' -- npx -y @modelcontextprotocol/server-github
./claw add openscad --apt openscad -- uvx openscad-mcp-server

# remote servers: OpenClaw connects to them directly
./claw add context7 --url https://mcp.context7.com/mcp
./claw add mydocs --url https://example.com/mcp -H 'Authorization: Bearer ${MYDOCS_KEY}'
```

**Edit `mcp.json`** and run `./claw up`:

```json
{
  "mcpServers": {
    "fetch":   { "command": "uvx", "args": ["mcp-server-fetch"] },
    "github":  { "command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"],
                 "env": { "GITHUB_PERSONAL_ACCESS_TOKEN": "${GITHUB_TOKEN}" } },
    "context7": { "url": "https://mcp.context7.com/mcp" },
    "old-one": { "command": "uvx", "args": ["something"], "enabled": false }
  }
}
```

`./claw remove NAME` removes a server. Its container stops and OpenClaw forgets it. `./claw list` shows what's configured.

### Keys

Put keys in `.env` (`GITHUB_TOKEN=...`) and refer to them as `${GITHUB_TOKEN}`. `${NAME:-default}`
also works. `mcp.json` holds no secrets, so you can commit it and carry your server list from machine
to machine. `.env` stays git-ignored.

- A local server gets only the `env` of its own entry.
- For a remote server, the `${...}` references in `headers` are stored as-is in OpenClaw's config.
  The OpenClaw container gets only those variables, so the key never lands in `openclaw.json`.

Two variables are always available. `${WORKSPACE}` is `/workspace`, the folder the agent and every
server share. `${HOST_WORKSPACE}` is that folder's real path on your machine, for servers that start
their own containers.

### What runs where

| Server type | How it runs |
|---|---|
| `"command"` (stdio) | Its own container from `claw-mcp-base` (Node 22 + `npx`, Python + `uvx`, git, Docker CLI), served over HTTP by [mcp-proxy](https://github.com/sparfenyuk/mcp-proxy) behind one bridge |
| `"url"` (streamable HTTP or SSE) | Nothing local. OpenClaw connects to it. The transport is guessed from the URL (`/sse` means SSE), or set it with `"transport"` / `"type"` |

Local servers start in `/workspace`. Their home folders (`data/mcp/homes/<name>`) and the package
cache (`data/mcp/cache`) persist, so packages download once.

### Per-server container options

Add a `"container"` object to an entry. It is specific to this repo; the server never sees it.

| Option | Meaning |
|---|---|
| `"apt": ["openscad"]` | Extra Debian packages; builds a small image just for this server |
| `"dockerfile": "x.Dockerfile"` | Build from `images/x.Dockerfile` (start it with `FROM claw-mcp-base:local`) |
| `"ports": ["8888:8888"]` | Publish a port (127.0.0.1 unless you give an address) |
| `"volumes": ["~/models:/models:ro"]` | Extra folders to mount |
| `"dockerSocket": true` | Give it the Docker socket. Required for `"command": "docker"` servers. See Security |

## Commands

```
./claw up [--pull]        set up, start, or apply changes (safe to re-run)
./claw down               stop (everything is kept)
./claw status             containers + configured servers
./claw logs [SERVICE] -f  e.g. ./claw logs openclaw -f, ./claw logs mcp-github
./claw dashboard          Control UI link with token
./claw cli ARGS...        the openclaw CLI, e.g. ./claw cli mcp status --verbose
./claw doctor             check config and probe every MCP server
./claw update             newest OpenClaw image + rebuilt MCP images
./claw rotate-token       new Control UI token
./claw reset [--all]      wipe OpenClaw state and caches (--all also wipes the workspace)
./claw compose ARGS...    raw docker compose with this project's files
```

If a server fails to start, `./claw up` names it. `./claw logs mcp-<name>` usually shows why. A
package that needs a missing system library wants `"apt"`. A breaking dependency release wants a
pin, e.g. `"args": ["--with", "mcp<2", "some-server"]`.

## Settings (`.env`)

| Variable | Default | |
|---|---|---|
| `OPENCLAW_MODEL` | `openrouter/anthropic/claude-sonnet-5-5` | `<provider>/<model>` |
| `OPENCLAW_API_KEY` | | Key for that provider. Changing it (or the provider) re-runs onboarding |
| `OPENCLAW_AUTH_CHOICE` | derived | Override onboarding's `--auth-choice` if the derived one is wrong |
| `OPENCLAW_GATEWAY_PORT` | `18789` | Control UI port |
| `OPENCLAW_BIND` | `127.0.0.1` | `0.0.0.0` to reach the UI from your LAN or Tailscale (the token is still required) |
| `OPENCLAW_IMAGE` | `ghcr.io/openclaw/openclaw:latest` | Pin a version for reproducible setups |
| `TELEGRAM_BOT_TOKEN` | | From @BotFather. Adds a Telegram channel so you can talk to it from your phone |
| `MCP_PORT` | `8096` | MCP bridge port on this machine |
| `MCP_TOKEN` | generated | Bearer token for the bridge |
| `CLAW_WORKSPACE` | `./data/workspace` | The shared workspace folder |
| `CLAW_PROJECT` | `openclaw` | Compose project name; change it to run two separate copies |

## Using the servers from other MCP clients

Every local server is also reachable from this machine. Claude Desktop, Cursor, VS Code and scripts
can all use the same containers:

```
http://127.0.0.1:8096/servers/<name>/mcp     (streamable HTTP)
http://127.0.0.1:8096/servers/<name>/sse     (SSE)
Header: Authorization: Bearer <MCP_TOKEN from .env>
```

## Layout

```
claw              the CLI
mcp.json          your MCP servers (commit it)
.env              keys and settings (git-ignored)
compose.yml       OpenClaw gateway + MCP bridge (Caddy)
mcp/Dockerfile    the runner image local servers start from
images/           your own Dockerfiles for servers that need more
lib/clawctl.py    turns mcp.json + .env into .generated/ (Compose services, routes, OpenClaw registration)
data/             OpenClaw state, MCP homes and caches, workspace (git-ignored)
```

## Security

- Everything listens on 127.0.0.1 only unless you change `OPENCLAW_BIND`. The Control UI needs the
  gateway token, and the bridge needs `MCP_TOKEN`.
- Each local server runs as your user, in its own container. It sees only its own keys, its own home folder and the
  workspace.
- `"dockerSocket": true` is effectively root on this machine. Only give it to servers you trust,
  never to one that runs code the agent writes.
- OpenClaw agents can run tools with the access you give them. Onboarding passes `--accept-risk` for
  you; read OpenClaw's [security notes](https://docs.openclaw.ai/gateway/security) before exposing the UI
  beyond your machine.

The onboarding and MCP-registration steps were checked against OpenClaw 2026.12.15.
