"""Environment variable facts: names only, never values.
Declared in `.env.example` / `.env.template` / `*.env.example`; used via os.environ / os.getenv /
process.env in Python and JS/TS sources. Real env files (.env, .env.local, ...) are never wanted."""
import re

VERSION = 1

_EXAMPLE_NAMES = {".env.example", ".env.template"}
_CODE_EXT = (".py", ".js", ".ts", ".jsx", ".tsx", ".mjs", ".cjs")

_DECL = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")
_Q = r"""\s*["']([A-Za-z_][A-Za-z0-9_]*)["']"""
_PY = re.compile(r"os\.environ\[" + _Q + r"\s*\]|os\.environ\.get\(" + _Q + r"|os\.getenv\(" + _Q)
_JS = re.compile(r"process\.env\.([A-Za-z_][A-Za-z0-9_]*)|process\.env\[" + _Q + r"\s*\]")


def _is_example(path):
    base = path.rsplit("/", 1)[-1]
    return base in _EXAMPLE_NAMES or base.endswith(".env.example")


def WANTS(path):
    return _is_example(path) or path.endswith(_CODE_EXT)


def scan(ctx, path, text):
    out = []
    if _is_example(path):
        for i, line in enumerate(text.splitlines(), 1):
            m = _DECL.match(line)
            if m:
                out.append({"name": m.group(1), "evidence": ctx.cite(path, i)})
        return {"env": out}
    rx = _PY if path.endswith(".py") else _JS
    for i, line in enumerate(text.splitlines(), 1):
        for m in rx.finditer(line):
            name = next(g for g in m.groups() if g)
            out.append({"name": name, "evidence": ctx.cite(path, i)})
    return {"env": out}
