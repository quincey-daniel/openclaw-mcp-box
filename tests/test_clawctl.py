"""Tests for lib/clawctl.py. Run: python3 -m pytest tests"""
import json
import os
import shlex
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import clawctl  # noqa: E402


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(clawctl, "ROOT", str(tmp_path))
    (tmp_path / "images").mkdir()
    env = tmp_path / ".env"
    env.write_text("OPENCLAW_MODEL=openrouter/x/y\nMCP_TOKEN=tok123\nMCP_PORT=8096\n"
                   "GITHUB_TOKEN=ghp_secret\nDOCS_KEY=dk\nOPENCLAW_GATEWAY_PORT=18789\n")
    return tmp_path


def run(repo, servers, **kw):
    mcp = repo / "mcp.json"
    mcp.write_text(json.dumps({"mcpServers": servers}))
    out = repo / ".generated"
    r = clawctl.render(str(mcp), str(repo / ".env"), str(out), str(repo / "data" / "state"),
                       uid=1000, gid=1000, **kw)
    compose = json.loads((out / "compose.mcp.json").read_text())["services"]
    return r, compose, out


def test_stdio_server(repo):
    r, compose, out = run(repo, {"github": {
        "command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"],
        "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": "${GITHUB_TOKEN}"}}})
    assert r["local"] == ["github"]
    svc = compose["mcp-github"]
    assert svc["image"] == "claw-mcp-base:local"
    assert svc["environment"]["GITHUB_PERSONAL_ACCESS_TOKEN"] == "ghp_secret"
    assert svc["environment"]["MCP_PROXY_AUTH_TOKEN"] == "tok123"
    assert "--named-server-config=/claw/servers.json" in svc["command"]
    proxy = json.loads((out / "servers" / "github.json").read_text())
    assert proxy == {"mcpServers": {"github": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"]}}}
    assert "handle /servers/github/*" in (out / "Caddyfile").read_text()
    script = (out / "register.sh").read_text()
    assert "oc mcp set github" in script
    assert "http://mcp-bridge:8096/servers/github/mcp" in script
    assert "Bearer ${MCP_TOKEN}" in script            # token stays a reference
    assert "tok123" not in script
    # generated files are private
    assert oct(os.stat(out / "compose.mcp.json").st_mode & 0o777) == "0o600"


def test_dollar_signs_escaped_for_compose(repo):
    (repo / ".env").write_text((repo / ".env").read_text() + "PW=a$b\n")
    _, compose, _ = run(repo, {"x": {"command": "uvx", "args": ["x"], "env": {"P": "${PW}"}}})
    assert compose["mcp-x"]["environment"]["P"] == "a$$b"


def test_remote_server_keeps_header_refs(repo):
    r, compose, out = run(repo, {"docs": {
        "url": "https://example.com/mcp", "headers": {"Authorization": "Bearer ${DOCS_KEY}"}}})
    assert r["remote"] == ["docs"] and compose == {}
    script = (out / "register.sh").read_text()
    reg = json.loads(shlex.split([l for l in script.splitlines() if "mcp set docs" in l][0])[4])
    assert reg == {"url": "https://example.com/mcp", "transport": "streamable-http",
                   "headers": {"Authorization": "Bearer ${DOCS_KEY}"}}
    assert (out / "openclaw.env").read_text() == "DOCS_KEY=dk\n"


def test_sse_detected_from_url(repo):
    _, _, out = run(repo, {"s": {"url": "https://example.com/sse"}})
    script = (out / "register.sh").read_text()
    assert '"transport"' not in [l for l in script.splitlines() if "mcp set s" in l][0]


def test_missing_variable(repo):
    with pytest.raises(clawctl.ConfigError, match=r"\$\{NOPE\}"):
        run(repo, {"x": {"command": "uvx", "args": ["${NOPE}"]}})


def test_default_variable(repo):
    _, compose, out = run(repo, {"x": {"command": "uvx", "args": ["--dir=${NOPE:-/tmp}", "${WORKSPACE}"]}})
    proxy = json.loads((out / "servers" / "x.json").read_text())
    assert proxy["mcpServers"]["x"]["args"] == ["--dir=/tmp", "/workspace"]


def test_docker_needs_socket_opt_in(repo):
    with pytest.raises(clawctl.ConfigError, match="dockerSocket"):
        run(repo, {"gh": {"command": "docker", "args": ["run", "-i", "--rm", "ghcr.io/github/github-mcp-server"]}})


def test_apt_packages_make_an_image(repo):
    _, compose, out = run(repo, {"cad": {"command": "uvx", "args": ["openscad-mcp"],
                                         "container": {"apt": ["openscad"], "ports": ["8888:8888"]}}})
    svc = compose["mcp-cad"]
    assert svc["image"] == "claw-mcp-cad:local"
    assert svc["build"] == {"context": "./.generated/images", "dockerfile": "cad.Dockerfile"}
    assert "openscad" in (out / "images" / "cad.Dockerfile").read_text()
    assert svc["ports"] == ["127.0.0.1:8888:8888"]


def test_disabled_server(repo):
    r, compose, out = run(repo, {"x": {"command": "uvx", "args": ["x"], "enabled": False}})
    assert compose == {} and r["disabled"] == ["x"]
    assert '"enabled": false' in (out / "register.sh").read_text()


def test_removed_server_is_unset(repo):
    (repo / "data" / "state").mkdir(parents=True)
    (repo / "data" / "state" / "mcp-managed").write_text("old\nx\n")
    _, _, out = run(repo, {"x": {"command": "uvx", "args": ["x"]}})
    script = (out / "register.sh").read_text()
    assert "oc mcp unset old" in script and "oc mcp unset x" not in script


@pytest.mark.parametrize("name", ["bad name", "-x", "bridge", "a.b", "x" * 64])
def test_bad_names(repo, name):
    with pytest.raises(clawctl.ConfigError):
        run(repo, {name: {"command": "uvx"}})


def test_config_hash_changes_with_config(repo):
    _, c1, _ = run(repo, {"x": {"command": "uvx", "args": ["a"]}})
    _, c2, _ = run(repo, {"x": {"command": "uvx", "args": ["b"]}})
    assert c1["mcp-x"]["labels"] != c2["mcp-x"]["labels"]


# ---- snippet import

@pytest.mark.parametrize("snippet", [
    {"mcpServers": {"fetch": {"command": "uvx", "args": ["mcp-server-fetch"]}}},
    {"servers": {"fetch": {"type": "stdio", "command": "uvx", "args": ["mcp-server-fetch"]}}},
    {"mcp": {"servers": {"fetch": {"command": "uvx", "args": ["mcp-server-fetch"]}}}},
    {"fetch": {"command": "uvx", "args": ["mcp-server-fetch"]}},
])
def test_extract_shapes(snippet):
    assert list(clawctl.extract_servers(snippet)) == ["fetch"]


def test_import_jsonc_and_bare_entry(repo, monkeypatch, tmp_path):
    f = tmp_path / "snip.json"
    f.write_text('// from a README\n"context7": {\n  "type": "http",\n  "url": "https://mcp.context7.com/mcp", // remote\n},\n')
    monkeypatch.setattr(clawctl, "MCP_FILE", str(repo / "mcp.json"))
    clawctl.cmd_import([str(f)])
    data = json.loads((repo / "mcp.json").read_text())
    assert data["mcpServers"]["context7"]["url"] == "https://mcp.context7.com/mcp"


def test_add_command(repo, monkeypatch):
    monkeypatch.setattr(clawctl, "MCP_FILE", str(repo / "mcp.json"))
    clawctl.cmd_add(["gh", "-e", "TOKEN=${GITHUB_TOKEN}", "--", "npx", "-y", "server-github"])
    clawctl.cmd_add(["docs", "--url", "https://x.dev/mcp", "-H", "Authorization: Bearer ${DOCS_KEY}"])
    data = json.loads((repo / "mcp.json").read_text())["mcpServers"]
    assert data["gh"] == {"command": "npx", "args": ["-y", "server-github"], "env": {"TOKEN": "${GITHUB_TOKEN}"}}
    assert data["docs"]["headers"] == {"Authorization": "Bearer ${DOCS_KEY}"}
    with pytest.raises(clawctl.ConfigError, match="already"):
        clawctl.cmd_add(["gh", "--", "npx", "x"])


def test_env_editing(tmp_path):
    p = str(tmp_path / ".env")
    open(p, "w").write("A=1\nB=\n")
    clawctl.write_env_value("B", "2", only_if_missing=True, path=p)
    clawctl.write_env_value("A", "9", only_if_missing=True, path=p)
    clawctl.write_env_value("C", "3", path=p)
    assert clawctl.read_env(p) == {"A": "1", "B": "2", "C": "3"}
    assert oct(os.stat(p).st_mode & 0o777) == "0o600"
