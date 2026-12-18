#!/usr/bin/env python3
"""Helper for ./claw. Standard library only, so the host needs nothing but python3.

  clawctl.py render                 mcp.json + .env  ->  .generated/ (compose file, routes, register script)
  clawctl.py list                   show the servers in mcp.json
  clawctl.py add NAME [opts] -- CMD ARGS...   add a stdio server
  clawctl.py add NAME --url URL [--header 'K: V']...  add a remote server
  clawctl.py import [FILE|-]        merge an MCP config snippet (the JSON most MCP READMEs show)
  clawctl.py remove NAME...         remove servers
  clawctl.py env-get KEY            print a value from .env
  clawctl.py env-set KEY VALUE      set a value in .env
  clawctl.py env-default KEY VALUE  set a value in .env only if it is missing or empty
  clawctl.py hash TEXT...           sha256 of the arguments (portable; macOS has no sha256sum)
  clawctl.py names                  print the names of the enabled, containerized servers
"""
import argparse
import hashlib
import json
import os
import re
import shlex
import stat
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MCP_FILE = os.path.join(ROOT, "mcp.json")
ENV_FILE = os.path.join(ROOT, ".env")
GEN = os.path.join(ROOT, ".generated")
STATE = os.path.join(ROOT, "data", "state")

BASE_IMAGE = "claw-mcp-base:local"
BRIDGE_PORT = 8096
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$")
VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
CONTAINER_KEYS = {"apt", "dockerfile", "dockerSocket", "ports", "volumes"}
# Keys copied as-is into OpenClaw's mcp.servers entry
OPENCLAW_PASSTHROUGH = {"toolFilter", "requestTimeoutMs", "connectionTimeoutMs", "auth", "oauth"}
RESERVED = {"bridge", "openclaw", "base", "__proto__"}


class ConfigError(Exception):
    pass


# ---------------------------------------------------------------- .env

def read_env(path=None):
    path = path or ENV_FILE
    env = {}
    if not os.path.exists(path):
        return env
    with open(path) as f:
        for line in f:
            m = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line.rstrip("\n"))
            if not m:
                continue
            v = m.group(2).strip()
            if len(v) > 1 and v[0] == v[-1] and v[0] in "'\"":
                v = v[1:-1]
            env[m.group(1)] = v
    return env


def write_env_value(key, value, only_if_missing=False, path=None):
    path = path or ENV_FILE
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
        raise ConfigError(f"bad .env key: {key}")
    if "\n" in value:
        raise ConfigError(f"value for {key} contains a newline")
    lines = open(path).read().splitlines() if os.path.exists(path) else []
    pat = re.compile(rf"\s*(?:export\s+)?{re.escape(key)}=(.*)$")
    for i, line in enumerate(lines):
        m = pat.match(line)
        if m:
            if only_if_missing and m.group(1).strip() not in ("", '""', "''"):
                return
            lines[i] = f"{key}={value}"
            break
    else:
        lines.append(f"{key}={value}")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(path, 0o600)


# ---------------------------------------------------------------- mcp.json

def load_mcp(path=None):
    path = path or MCP_FILE
    if not os.path.exists(path):
        return {"mcpServers": {}}
    try:
        data = json.load(open(path))
    except json.JSONDecodeError as e:
        raise ConfigError(f"mcp.json is not valid JSON: {e}")
    if not isinstance(data, dict) or not isinstance(data.get("mcpServers", {}), dict):
        raise ConfigError('mcp.json must look like { "mcpServers": { "<name>": { ... } } }')
    data.setdefault("mcpServers", {})
    return data


def save_mcp(data, path=None):
    path = path or MCP_FILE
    with open(path, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


def extract_servers(snippet):
    """Accepts the shapes MCP READMEs use:
    {"mcpServers": {...}}  (Claude Desktop, Cursor, most READMEs)
    {"servers": {...}}     (VS Code)
    {"mcp": {"servers": {...}}} (VS Code settings.json, OpenClaw)
    {"<name>": {"command"...}} (a bare entry map)
    {"command": ...} / {"url": ...} (a single unnamed entry; returns {None: entry})"""
    if not isinstance(snippet, dict):
        raise ConfigError("snippet must be a JSON object")
    if "mcpServers" in snippet:
        return snippet["mcpServers"]
    if "servers" in snippet and isinstance(snippet["servers"], dict):
        return snippet["servers"]
    if isinstance(snippet.get("mcp"), dict) and isinstance(snippet["mcp"].get("servers"), dict):
        return snippet["mcp"]["servers"]
    if "command" in snippet or "url" in snippet:
        return {None: snippet}
    if snippet and all(isinstance(v, dict) and ("command" in v or "url" in v) for v in snippet.values()):
        return snippet
    raise ConfigError("could not find any MCP servers in the snippet")


def normalize_entry(name, entry):
    """Validates one entry and returns it in a canonical form."""
    if not isinstance(name, str) or not NAME_RE.match(name) or name.lower() in RESERVED:
        raise ConfigError(f'"{name}" cannot be a server name (letters, digits, - and _, max 63; not {", ".join(sorted(RESERVED))})')
    if not isinstance(entry, dict):
        raise ConfigError(f'"{name}": entry must be an object')
    e = dict(entry)
    kind = str(e.pop("type", "") or "").lower()
    if "command" in e and "url" in e:
        raise ConfigError(f'"{name}": give either "command" (local) or "url" (remote), not both')
    if "command" not in e and "url" not in e:
        raise ConfigError(f'"{name}": needs "command" (local server) or "url" (remote server)')
    if "command" in e:
        if not isinstance(e["command"], str) or not e["command"].strip():
            raise ConfigError(f'"{name}": "command" must be a non-empty string')
        args = e.get("args", [])
        if not isinstance(args, list) or not all(isinstance(a, (str, int, float)) for a in args):
            raise ConfigError(f'"{name}": "args" must be a list of strings')
        e["args"] = [str(a) for a in args]
        if not e["args"]:
            e.pop("args")
        if e.get("command") == "docker" and not (e.get("container") or {}).get("dockerSocket"):
            raise ConfigError(
                f'"{name}" runs "docker", so it needs "container": {{"dockerSocket": true}}. '
                "That gives it root-level access to this machine; only do it for images you trust.")
    else:
        if not isinstance(e["url"], str) or not re.match(r"^https?://", e["url"]):
            raise ConfigError(f'"{name}": "url" must start with http:// or https://')
        t = str(e.pop("transport", "") or kind or "").lower().replace("_", "-")
        if t in ("http", "streamable-http", "streamablehttp", "streamable"):
            e["transport"] = "streamable-http"
        elif t == "sse":
            e["transport"] = "sse"
        elif t == "":
            path = e["url"].split("?")[0].rstrip("/")
            e["transport"] = "sse" if path.endswith("/sse") else "streamable-http"
        else:
            raise ConfigError(f'"{name}": unknown transport "{t}" (use streamable-http or sse)')
        if "container" in e:
            raise ConfigError(f'"{name}": "container" options only apply to local (command) servers')
    for k in ("env", "headers"):
        if k in e and (not isinstance(e[k], dict) or not all(isinstance(v, (str, int, float, bool)) for v in e[k].values())):
            raise ConfigError(f'"{name}": "{k}" must be an object of strings')
        if k in e:
            e[k] = {str(a): str(b).lower() if isinstance(b, bool) else str(b) for a, b in e[k].items()}
    c = e.get("container")
    if c is not None:
        if not isinstance(c, dict):
            raise ConfigError(f'"{name}": "container" must be an object')
        unknown = set(c) - CONTAINER_KEYS
        if unknown:
            raise ConfigError(f'"{name}": unknown container option(s): {", ".join(sorted(unknown))} '
                              f'(allowed: {", ".join(sorted(CONTAINER_KEYS))})')
        for k in ("apt", "ports", "volumes"):
            if k in c and (not isinstance(c[k], list) or not all(isinstance(x, str) for x in c[k])):
                raise ConfigError(f'"{name}": container.{k} must be a list of strings')
        for p in c.get("apt", []):
            if not re.fullmatch(r"[a-z0-9][a-z0-9+.:=~-]*", p):
                raise ConfigError(f'"{name}": "{p}" is not an apt package name')
        if "dockerfile" in c:
            df = c["dockerfile"]
            if not isinstance(df, str) or os.path.basename(df) != df:
                raise ConfigError(f'"{name}": container.dockerfile must be a file name inside images/')
    if "enabled" in e and not isinstance(e["enabled"], bool):
        raise ConfigError(f'"{name}": "enabled" must be true or false')
    return e


# ---------------------------------------------------------------- variables

def make_resolver(env, missing):
    def sub(m):
        key, default = m.group(1), m.group(2)
        if env.get(key, "") != "":
            return env[key]
        if default is not None:
            return default
        missing.add(key)
        return ""
    return lambda s: VAR_RE.sub(sub, s)


def deep_map(x, fn):
    if isinstance(x, dict):
        return {k: deep_map(v, fn) for k, v in x.items()}
    if isinstance(x, list):
        return [deep_map(v, fn) for v in x]
    if isinstance(x, str):
        return fn(x)
    return x


def compose_escape(x):
    return deep_map(x, lambda s: s.replace("$", "$$"))


# ---------------------------------------------------------------- render

def host_workspace(env):
    ws = env.get("CLAW_WORKSPACE") or "./data/workspace"
    return os.path.normpath(os.path.join(ROOT, os.path.expanduser(ws)))


def docker_socket_gid():
    try:
        st = os.stat("/var/run/docker.sock")
        if stat.S_ISSOCK(st.st_mode):
            return str(st.st_gid)
    except OSError:
        pass
    return None


def render(mcp_path=None, env_path=None, out=None, state=None, uid=None, gid=None):
    mcp_path, env_path = mcp_path or MCP_FILE, env_path or ENV_FILE
    out, state = out or GEN, state or STATE
    env = read_env(env_path)
    data = load_mcp(mcp_path)
    uid = str(os.getuid() if uid is None else uid)
    gid = str(os.getgid() if gid is None else gid)
    ws_host = host_workspace(env)
    builtins = {"WORKSPACE": "/workspace", "HOST_WORKSPACE": ws_host}
    lookup = {**env, **builtins}

    servers = {}
    for name, entry in data["mcpServers"].items():
        servers[name] = normalize_entry(name, entry)

    missing = set()
    resolve = make_resolver(lookup, missing)

    services, routes, registrations, openclaw_env = {}, [], {}, {}
    images = {}
    for name, e in servers.items():
        enabled = e.get("enabled", True)
        reg = {k: e[k] for k in OPENCLAW_PASSTHROUGH if k in e}
        if not enabled:
            reg["enabled"] = False

        if "url" in e:
            # Remote server: OpenClaw connects to it directly. Header values keep their ${VAR}
            # references; OpenClaw fills them in from its own environment, which gets just those vars.
            reg["url"] = resolve(e["url"])
            if e["transport"] == "streamable-http":
                reg["transport"] = "streamable-http"
            if e.get("headers"):
                reg["headers"] = e["headers"]
                for v in e["headers"].values():
                    for m in VAR_RE.finditer(v):
                        key = m.group(1)
                        if lookup.get(key, "") == "" and m.group(2) is None:
                            missing.add(key)
                        elif key not in builtins:
                            openclaw_env[key] = lookup.get(key) or m.group(2) or ""
            registrations[name] = reg
            continue

        # Local (stdio) server: its own container, behind the bridge
        reg.update({
            "url": f"http://mcp-bridge:{BRIDGE_PORT}/servers/{name}/mcp",
            "transport": "streamable-http",
            "headers": {"Authorization": "Bearer ${MCP_TOKEN}"},
        })
        registrations[name] = reg
        if not enabled:
            continue

        c = e.get("container") or {}
        proxy_entry = {"command": resolve(e["command"])}
        if e.get("args"):
            proxy_entry["args"] = [resolve(a) for a in e["args"]]
        server_env = {k: resolve(v) for k, v in (e.get("env") or {}).items()}

        image = BASE_IMAGE
        build = None
        if c.get("dockerfile"):
            df = c["dockerfile"]
            if not os.path.isfile(os.path.join(ROOT, "images", df)):
                raise ConfigError(f'"{name}": images/{df} does not exist')
            image = f"claw-mcp-{name.lower()}:local"
            build = {"context": "./images", "dockerfile": df}
        elif c.get("apt"):
            image = f"claw-mcp-{name.lower()}:local"
            images[f"{name}.Dockerfile"] = (
                f"FROM {BASE_IMAGE}\nUSER root\n"
                "RUN apt-get update \\\n && apt-get install -y --no-install-recommends "
                + " ".join(c["apt"]) + " \\\n && rm -rf /var/lib/apt/lists/*\n")
            build = {"context": "./.generated/images", "dockerfile": f"{name}.Dockerfile"}

        # Relative paths: Compose resolves them from the repo root (the first compose file's folder)
        volumes = [
            f"./.generated/servers/{name}.json:/claw/servers.json:ro",
            f"./data/mcp/homes/{name}:/home/mcp",
            "./data/mcp/cache:/cache",
            f"{ws_host}:/workspace",
        ]
        for v in c.get("volumes", []):
            v = resolve(v)
            parts = v.split(":")
            if len(parts) < 2:
                raise ConfigError(f'"{name}": volume "{v}" must be HOST:CONTAINER[:ro]')
            host = parts[0]
            if not os.path.isabs(os.path.expanduser(host)):
                host = os.path.normpath(os.path.join(ROOT, host))
            volumes.append(":".join([os.path.expanduser(host)] + parts[1:]))

        svc = {
            "image": image,
            "user": f"{uid}:{gid}",
            "working_dir": "/workspace",
            "environment": {
                **server_env,
                "MCP_PROXY_AUTH_TOKEN": env.get("MCP_TOKEN", ""),
                "WORKSPACE": "/workspace",
                "HOST_WORKSPACE": ws_host,
            },
            "volumes": volumes,
            "command": [
                "mcp-proxy", "--host=0.0.0.0", f"--port={BRIDGE_PORT}",
                "--named-server-config=/claw/servers.json", "--pass-environment",
                f"--allowed-host=mcp-bridge:{BRIDGE_PORT}",
                f"--allowed-host=localhost:{env.get('MCP_PORT') or BRIDGE_PORT}",
                f"--allowed-host=127.0.0.1:{env.get('MCP_PORT') or BRIDGE_PORT}",
            ],
            "networks": ["claw"],
            "init": True,
            "restart": "unless-stopped",
        }
        if build:
            svc["build"] = build
        else:
            svc["pull_policy"] = "never"   # built locally by ./claw
        if c.get("dockerSocket"):
            sock_gid = docker_socket_gid()
            if sock_gid is None:
                raise ConfigError(f'"{name}" asks for the Docker socket, but /var/run/docker.sock was not found')
            svc["volumes"].append("/var/run/docker.sock:/var/run/docker.sock")
            svc["group_add"] = [sock_gid]
        for p in c.get("ports", []):
            p = resolve(p)
            svc.setdefault("ports", []).append(p if p.count(":") >= 2 else f"127.0.0.1:{p}")

        proxy_cfg = {"mcpServers": {name: proxy_entry}}
        # Containers are recreated when what they run changes (the config file is a bind mount,
        # so Compose would not notice on its own).
        digest = hashlib.sha256(json.dumps([proxy_cfg, svc, images.get(f"{name}.Dockerfile")],
                                           sort_keys=True).encode()).hexdigest()[:16]
        svc["labels"] = {"claw.config-hash": digest}
        services[f"mcp-{name}"] = (svc, proxy_cfg)
        routes.append(name)

    if missing:
        raise ConfigError("mcp.json uses " + ", ".join(f"${{{k}}}" for k in sorted(missing))
                          + ", which " + ("is" if len(missing) == 1 else "are") + " not set in .env")

    # ---- write everything
    import shutil
    if os.path.isdir(out):
        shutil.rmtree(out)
    old_umask = os.umask(0o077)   # these files hold keys from .env
    try:
        os.makedirs(os.path.join(out, "servers"))
        os.makedirs(os.path.join(out, "images"))
        for fname, text in images.items():
            open(os.path.join(out, "images", fname), "w").write(text)
        compose_services = {}
        for sname, (svc, proxy_cfg) in services.items():
            name = sname[len("mcp-"):]
            with open(os.path.join(out, "servers", f"{name}.json"), "w") as f:
                json.dump(proxy_cfg, f, indent=2)
            compose_services[sname] = svc
        with open(os.path.join(out, "compose.mcp.json"), "w") as f:
            json.dump({"services": compose_escape(compose_services)}, f, indent=2)
        with open(os.path.join(out, "Caddyfile"), "w") as f:
            f.write(caddyfile(routes))
        with open(os.path.join(out, "openclaw.env"), "w") as f:
            for k, v in sorted(openclaw_env.items()):
                f.write(f"{k}={v}\n")
        previous = read_lines(os.path.join(state, "mcp-managed"))
        with open(os.path.join(out, "register.sh"), "w") as f:
            f.write(register_script(registrations, previous, env))
        with open(os.path.join(out, "managed.txt"), "w") as f:
            f.write("".join(n + "\n" for n in sorted(registrations)))
        with open(os.path.join(out, "names.txt"), "w") as f:
            f.write("".join(n + "\n" for n in routes))
    finally:
        os.umask(old_umask)
    for name in routes:
        os.makedirs(os.path.join(ROOT, "data", "mcp", "homes", name), exist_ok=True)
    os.makedirs(os.path.join(ROOT, "data", "mcp", "cache"), exist_ok=True)
    os.makedirs(ws_host, exist_ok=True)
    return {"local": routes, "remote": sorted(n for n, e in servers.items() if "url" in e),
            "disabled": sorted(n for n, e in servers.items() if e.get("enabled") is False)}


def read_lines(path):
    try:
        return [l.strip() for l in open(path) if l.strip()]
    except OSError:
        return []


def caddyfile(names):
    out = ["{", "\tauto_https off", "\tadmin off", "}", f":{BRIDGE_PORT} {{",
           "\thandle /status {", "\t\trespond 200", "\t}"]
    for n in names:
        out += [f"\thandle /servers/{n}/* {{",
                f"\t\treverse_proxy mcp-{n}:{BRIDGE_PORT} {{",
                "\t\t\tflush_interval -1", "\t\t}", "\t}"]
    out += ["\thandle {", "\t\trespond 404", "\t}", "}", ""]
    return "\n".join(out)


def register_script(registrations, previous, env):
    """Shell script run once inside the OpenClaw image: applies settings and MCP servers."""
    port = env.get("OPENCLAW_GATEWAY_PORT") or "18789"
    model = env.get("OPENCLAW_MODEL", "")
    batch = [
        {"path": "gateway.mode", "value": "local"},
        {"path": "gateway.controlUi.allowedOrigins",
         "value": [f"http://localhost:{port}", f"http://127.0.0.1:{port}"]},
    ]
    if model:
        batch.append({"path": "agents.defaults.model.primary", "value": model})
    q = shlex.quote
    lines = [
        "#!/bin/sh",
        "# Generated by ./claw from mcp.json and .env. Runs inside the OpenClaw image.",
        "set -e",
        'oc() { node dist/index.js "$@"; }',
        f"oc config set --batch-json {q(json.dumps(batch))} >/dev/null",
    ]
    for name, reg in sorted(registrations.items()):
        lines.append(f"echo '  + {name}'")
        lines.append(f"oc mcp set {q(name)} {q(json.dumps(reg))} >/dev/null")
    for name in previous:
        if name not in registrations:
            lines.append(f"echo '  - {name}'")
            lines.append(f"oc mcp unset {q(name)} >/dev/null 2>&1 || true")
    if env.get("TELEGRAM_BOT_TOKEN"):
        lines += [
            "if [ ! -f /home/node/.openclaw/.claw-telegram ]; then",
            '  if oc channels add --channel telegram --token "$TELEGRAM_BOT_TOKEN" >/dev/null; then',
            "    touch /home/node/.openclaw/.claw-telegram; echo '  telegram channel added'",
            "  else echo '  could not add the Telegram channel; try: ./claw cli channels add --channel telegram' >&2; fi",
            "fi",
        ]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- editing commands

def cmd_add(argv):
    p = argparse.ArgumentParser(prog="claw add", description="Add an MCP server to mcp.json.")
    p.add_argument("name")
    p.add_argument("--url", help="remote server URL (instead of a command)")
    p.add_argument("--transport", choices=["streamable-http", "sse"])
    p.add_argument("--header", "-H", action="append", default=[], help="'Name: value' (remote servers)")
    p.add_argument("--env", "-e", action="append", default=[], help="KEY=VALUE (use ${VAR} to read .env)")
    p.add_argument("--apt", action="append", default=[], help="extra apt package for this server's image")
    p.add_argument("--docker-socket", action="store_true", help="give the server the Docker socket")
    p.add_argument("--port", action="append", default=[], help="publish a port, e.g. 8888:8888")
    p.add_argument("--force", action="store_true", help="replace an existing server with this name")
    if "--" in argv:
        i = argv.index("--")
        opts, cmd = argv[:i], argv[i + 1:]
    else:
        opts, cmd = argv, []
    a = p.parse_args(opts)
    if bool(a.url) == bool(cmd):
        p.error("give either --url URL or -- COMMAND [ARGS...]")
    entry = {}
    if a.url:
        entry["url"] = a.url
        if a.transport:
            entry["transport"] = a.transport
        if a.header:
            entry["headers"] = {}
            for h in a.header:
                if ":" not in h:
                    p.error(f"header must be 'Name: value' (got {h})")
                k, v = h.split(":", 1)
                entry["headers"][k.strip()] = v.strip()
    else:
        entry["command"] = cmd[0]
        if cmd[1:]:
            entry["args"] = cmd[1:]
    if a.env:
        entry["env"] = {}
        for kv in a.env:
            if "=" not in kv:
                p.error(f"--env must be KEY=VALUE (got {kv})")
            k, v = kv.split("=", 1)
            entry["env"][k] = v
    c = {}
    if a.apt:
        c["apt"] = a.apt
    if a.docker_socket:
        c["dockerSocket"] = True
    if a.port:
        c["ports"] = a.port
    if c:
        entry["container"] = c
    add_servers({a.name: entry}, force=a.force)


def add_servers(servers, force=False, path=None):
    data = load_mcp(path)
    for name, entry in servers.items():
        normalize_entry(name, entry)   # validate before writing anything
        if name in data["mcpServers"] and not force:
            raise ConfigError(f'"{name}" is already in mcp.json (use --force to replace it)')
    for name, entry in servers.items():
        data["mcpServers"][name] = entry
        print(f"added {name}")
    save_mcp(data, path)


def cmd_import(argv):
    p = argparse.ArgumentParser(prog="claw import",
                                description="Merge an MCP config snippet (from a README) into mcp.json.")
    p.add_argument("file", nargs="?", default="-", help="JSON file, or - for stdin (default)")
    p.add_argument("--name", help="name for a snippet that is a single unnamed entry")
    p.add_argument("--force", action="store_true", help="replace servers that already exist")
    a = p.parse_args(argv)
    if a.file == "-":
        if sys.stdin.isatty():
            print("Paste the JSON, then press Ctrl-D:", file=sys.stderr)
        text = sys.stdin.read()
    else:
        text = open(a.file).read()
    text = strip_jsonc(text)
    try:
        snippet = json.loads(text)
    except json.JSONDecodeError:
        try:   # READMEs often show just  "name": { ... }  without the outer braces
            snippet = json.loads("{" + text.strip().rstrip(",") + "}")
        except json.JSONDecodeError as e:
            raise ConfigError(f"not valid JSON: {e}")
    servers = extract_servers(snippet)
    if None in servers:
        if not a.name:
            raise ConfigError("the snippet is a single unnamed server; give it a name with --name NAME")
        servers = {a.name: servers[None]}
    add_servers(servers, force=a.force)


def strip_jsonc(text):
    """Removes // and /* */ comments and trailing commas (VS Code style JSON), outside strings."""
    out, i, n, in_str = [], 0, len(text), False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1]); i += 2; continue
            if ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True; out.append(ch)
        elif text.startswith("//", i):
            while i < n and text[i] != "\n":
                i += 1
            continue
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
            continue
        else:
            out.append(ch)
        i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def cmd_remove(argv):
    p = argparse.ArgumentParser(prog="claw remove")
    p.add_argument("names", nargs="+")
    a = p.parse_args(argv)
    data = load_mcp()
    for n in a.names:
        if n not in data["mcpServers"]:
            raise ConfigError(f'"{n}" is not in mcp.json')
    for n in a.names:
        del data["mcpServers"][n]
        print(f"removed {n}")
    save_mcp(data)


def cmd_list(_argv):
    data = load_mcp()
    if not data["mcpServers"]:
        print("No MCP servers in mcp.json. Add one with ./claw add or ./claw import.")
        return
    for name, e in data["mcpServers"].items():
        off = "  (disabled)" if e.get("enabled") is False else ""
        if "url" in e:
            print(f"  {name:<20} remote  {e['url']}{off}")
        else:
            cmd = " ".join([str(e.get("command", ""))] + [str(x) for x in e.get("args", [])])
            print(f"  {name:<20} local   {cmd}{off}")


def main(argv):
    if not argv:
        print(__doc__)
        return 1
    cmd, rest = argv[0], argv[1:]
    try:
        if cmd == "render":
            r = render()
            print(json.dumps(r))
        elif cmd == "add":
            cmd_add(rest)
        elif cmd == "import":
            cmd_import(rest)
        elif cmd == "remove":
            cmd_remove(rest)
        elif cmd == "list":
            cmd_list(rest)
        elif cmd == "names":
            print("\n".join(read_lines(os.path.join(GEN, "names.txt"))))
        elif cmd == "env-get":
            print(read_env().get(rest[0], ""))
        elif cmd == "env-set":
            write_env_value(rest[0], rest[1])
        elif cmd == "env-default":
            write_env_value(rest[0], rest[1], only_if_missing=True)
        elif cmd == "hash":
            print(hashlib.sha256("\n".join(rest).encode()).hexdigest())
        else:
            print(f"unknown command: {cmd}", file=sys.stderr)
            return 1
    except ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
