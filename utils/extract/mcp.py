"""MCP server facts: {name, evidence}.
Definitions in code: Python `FastMCP("name")` / `FastMCP(name=...)`, `Server("name")` (mcp SDK, file must
import mcp), JS/TS `new McpServer({name: "x"})` / `new Server({name: "x"})` / `new FastMCP({name})`,
Go `server.NewMCPServer("x", ...)`. `@mcp.tool` registrations belong to the server defined in the same
file (so they add no extra fact); a decorator on a server defined elsewhere cannot be named.
Config: `mcpServers` (or `servers` in mcp.json) in .mcp.json / mcp.json / claude_desktop_config.json."""
import json
import re

from .http import Src, call_args, is_test, kwarg, lang_of, literal, split_top

VERSION = 1

_CONFIGS = {".mcp.json", "mcp.json", "claude_desktop_config.json"}
_CODE = {"py", "js", "ts", "go"}
_PY = re.compile(r"(?<![\w.])(?:[\w]+\.)*(FastMCP|Server)\s*\(")
_JS = re.compile(r"new\s+(McpServer|Server|FastMCP)\s*\(")
_GO = re.compile(r"(?<![\w])(?:[\w]+\.)?(NewMCPServer|NewServer)\s*\(")
_NAME_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.\-/:@]{0,80}$")


def WANTS(path):
    return path.rsplit("/", 1)[-1] in _CONFIGS or (lang_of(path) in _CODE and not is_test(path))


def _name_of(expr):
    lit = literal(expr or "")
    if not lit or lit[0] and "{" in lit[1]:
        return None
    return lit[1].strip() if _NAME_OK.match(lit[1].strip()) else None


def _config(ctx, path, text):
    try:
        d = json.loads(text)
    except ValueError:
        return []
    if not isinstance(d, dict):
        return []
    block = d.get("mcpServers")
    if not isinstance(block, dict) and path.rsplit("/", 1)[-1] == "mcp.json":
        block = d.get("servers")
    if not isinstance(block, dict):
        return []
    lines = text.splitlines()
    out, start = [], 0
    for i, ln in enumerate(lines):
        if re.search(r'"(?:mcpServers|servers)"\s*:', ln):
            start = i
            break
    for name in block:
        line = next((i + 1 for i in range(start, len(lines))
                     if re.search(r'"' + re.escape(name) + r'"\s*:', lines[i])), start + 1)
        out.append({"name": name, "evidence": ctx.cite(path, line)})
    return out


def scan(ctx, path, text):
    if path.rsplit("/", 1)[-1] in _CONFIGS:
        return {"mcp_servers": _config(ctx, path, text)}
    lang = lang_of(path)
    src = Src(text, lang)
    t, out = src.text, []
    mcp_hint = re.search(r"mcp", t, re.I) is not None
    if not mcp_hint:
        return {"mcp_servers": []}
    rx = {"py": _PY, "js": _JS, "ts": _JS, "go": _GO}[lang]
    for m in rx.finditer(t):
        kind = m.group(1)
        if kind in ("Server", "NewServer") and not re.search(
                r"from\s+mcp|import\s+mcp|modelcontextprotocol|mark3labs/mcp-go|mcp-go|@modelcontextprotocol", t):
            continue
        parts = split_top(call_args(t, m.end() - 1) or "")
        name = None
        if parts:
            if parts[0].startswith("{"):
                name = _name_of(kwarg(split_top(parts[0].strip("{} \n")), "name"))
            else:
                expr = kwarg(parts, "name") or parts[0]
                if re.fullmatch(r"[A-Za-z_]\w*", expr):      # NAME = "x" defined in the same file
                    cm = re.search(r"^[ \t]*" + expr + r"[ \t]*(?::[^=\n]+)?=[ \t]*(\S[^\n]*)$", t, re.M)
                    expr = cm.group(1).strip() if cm else expr
                name = _name_of(expr)
        if name:
            out.append({"name": name, "evidence": ctx.cite(path, src.ln(m.start()))})
    return {"mcp_servers": out}
