"""Package facts: what a repo publishes and what it depends on, from manifests.
Manifests: package.json, pyproject.toml, requirements*.txt, go.mod, Cargo.toml, composer.json.
Evidence is the manifest path:line of the declaration."""
import json
import re
import tomllib

VERSION = 1

_REQ = re.compile(r"requirements[\w.\-]*\.txt")
_NAMES = {"package.json", "pyproject.toml", "go.mod", "Cargo.toml", "composer.json"}


def WANTS(path):
    base = path.rsplit("/", 1)[-1]
    return base in _NAMES or bool(_REQ.fullmatch(base))


def _pynorm(name):
    return name.lower().replace("_", "-")


def _find(lines, pattern, start=0):
    """1-based number of the first line at/after 0-based `start` matching `pattern`, else None."""
    rx = re.compile(pattern)
    for i in range(start, len(lines)):
        if rx.search(lines[i]):
            return i + 1
    return None


def _out(publishes, depends):
    return {"packages": {"publishes": publishes, "depends": depends}}


# -- JSON manifests -----------------------------------------------------------------------------

def _json_manifest(ctx, path, text, ecosystem, sections, skip=lambda n: False):
    try:
        d = json.loads(text)
    except ValueError:
        return {}
    if not isinstance(d, dict):
        return {}
    lines = text.splitlines()
    pub, dep = [], []
    name = d.get("name")
    if isinstance(name, str) and name and not d.get("private"):
        pub.append({"name": name, "ecosystem": ecosystem,
                    "evidence": ctx.cite(path, _find(lines, r'"name"\s*:') or 1)})
    for sect in sections:
        block = d.get(sect)
        if not isinstance(block, dict):
            continue
        start = (_find(lines, rf'"{sect}"\s*:') or 1) - 1
        for dn, dv in block.items():
            if skip(dn):
                continue
            ln = _find(lines, rf'"{re.escape(dn)}"\s*:', start) or start + 1
            dep.append({"name": dn, "ecosystem": ecosystem,
                        "version": dv if isinstance(dv, str) else "", "evidence": ctx.cite(path, ln)})
    return _out(pub, dep)


def _composer_skip(n):
    return n == "php" or n.startswith("ext-") or n.startswith("lib-")


# -- TOML manifests -----------------------------------------------------------------------------

_PYDEP = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*(.*)$")


def _pep508(spec):
    m = _PYDEP.match(spec)
    if not m:
        return None, ""
    rest = m.group(2).split(";")[0].strip()
    if rest.startswith("@"):
        rest = ""
    return _pynorm(m.group(1)), rest.replace(" ", "")


def _pyproject(ctx, path, text):
    try:
        d = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return {}
    lines = text.splitlines()
    pub, dep = [], []

    def header(h):
        return (_find(lines, r"^\s*\[" + re.escape(h) + r"\]\s*$") or 0) - 1

    proj = d.get("project") if isinstance(d.get("project"), dict) else {}
    if isinstance(proj.get("name"), str):
        h = header("project")
        pub.append({"name": _pynorm(proj["name"]), "ecosystem": "pypi",
                    "evidence": ctx.cite(path, _find(lines, r"^\s*name\s*=", max(h, 0)) or h + 1)})
    deps = proj.get("dependencies")
    if isinstance(deps, list):
        start = (_find(lines, r"^\s*dependencies\s*=", max(header("project"), 0)) or 1) - 1
        for raw in deps:
            name, ver = _pep508(raw) if isinstance(raw, str) else (None, "")
            if not name:
                continue
            ln = _find(lines, r"""["']""" + re.escape(raw) + r"""["']""", start) or start + 1
            dep.append({"name": name, "ecosystem": "pypi", "version": ver, "evidence": ctx.cite(path, ln)})

    poetry = (d.get("tool") or {}).get("poetry")
    if isinstance(poetry, dict):
        if not pub and isinstance(poetry.get("name"), str):
            h = header("tool.poetry")
            pub.append({"name": _pynorm(poetry["name"]), "ecosystem": "pypi",
                        "evidence": ctx.cite(path, _find(lines, r"^\s*name\s*=", max(h, 0)) or h + 1)})
        blocks = [("tool.poetry.dependencies", poetry.get("dependencies")),
                  ("tool.poetry.dev-dependencies", poetry.get("dev-dependencies"))]
        for g, gv in (poetry.get("group") or {}).items():
            if isinstance(gv, dict):
                blocks.append((f"tool.poetry.group.{g}.dependencies", gv.get("dependencies")))
        for hname, block in blocks:
            if not isinstance(block, dict):
                continue
            h = header(hname)
            for dn, dv in block.items():
                if dn.lower() == "python":
                    continue
                ver = dv if isinstance(dv, str) else (dv.get("version", "") if isinstance(dv, dict) else "")
                ln = _find(lines, r"""^\s*["']?""" + re.escape(dn) + r"""["']?\s*=""", max(h, 0)) or h + 1
                dep.append({"name": _pynorm(dn), "ecosystem": "pypi", "version": str(ver),
                            "evidence": ctx.cite(path, ln)})
    return _out(pub, dep)


def _cargo(ctx, path, text):
    try:
        d = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return {}
    lines = text.splitlines()
    pub, dep = [], []
    pkg = d.get("package")
    if isinstance(pkg, dict) and isinstance(pkg.get("name"), str):
        h = (_find(lines, r"^\s*\[package\]\s*$") or 1) - 1
        pub.append({"name": pkg["name"], "ecosystem": "cargo",
                    "evidence": ctx.cite(path, _find(lines, r"^\s*name\s*=", h) or h + 1)})
    for sect in ("dependencies", "dev-dependencies", "build-dependencies"):
        block = d.get(sect)
        if not isinstance(block, dict):
            continue
        h = (_find(lines, r"^\s*\[" + re.escape(sect) + r"\]\s*$") or 1) - 1
        for dn, dv in block.items():
            ver = dv if isinstance(dv, str) else (dv.get("version", "") if isinstance(dv, dict) else "")
            ln = (_find(lines, r"^\s*" + re.escape(dn) + r"\s*=", h)
                  or _find(lines, r"^\s*\[" + re.escape(sect) + r"\." + re.escape(dn) + r"\]")
                  or h + 1)
            dep.append({"name": dn, "ecosystem": "cargo", "version": ver, "evidence": ctx.cite(path, ln)})
    return _out(pub, dep)


# -- line based manifests -----------------------------------------------------------------------

def _requirements(ctx, path, text):
    dep = []
    for i, line in enumerate(text.splitlines(), 1):
        s = line.split(" #")[0].strip()
        if not s or s.startswith(("#", "-", ".", "/")) or "://" in s.split(";")[0].split("@")[0]:
            continue
        name, ver = _pep508(s)
        if name:
            dep.append({"name": name, "ecosystem": "pypi", "version": ver, "evidence": ctx.cite(path, i)})
    return _out([], dep)


def _gomod(ctx, path, text):
    pub, dep, block = [], [], False
    for i, line in enumerate(text.splitlines(), 1):
        s = line.split("//")[0].strip()
        if "// indirect" in line:
            continue
        if not block:
            m = re.match(r"module\s+(\S+)", s)
            if m:
                pub.append({"name": m.group(1).strip('"'), "ecosystem": "go", "evidence": ctx.cite(path, i)})
                continue
            if re.match(r"require\s*\($", s):
                block = True
                continue
            m = re.match(r"require\s+(\S+)\s+(v\S+)", s)
        else:
            if s == ")":
                block = False
                continue
            m = re.match(r"(\S+)\s+(v\S+)", s)
        if m:
            dep.append({"name": m.group(1).strip('"'), "ecosystem": "go", "version": m.group(2),
                        "evidence": ctx.cite(path, i)})
    return _out(pub, dep)


def scan(ctx, path, text):
    base = path.rsplit("/", 1)[-1]
    if base == "package.json":
        return _json_manifest(ctx, path, text, "npm", ("dependencies", "devDependencies"))
    if base == "composer.json":
        return _json_manifest(ctx, path, text, "composer", ("require", "require-dev"), _composer_skip)
    if base == "pyproject.toml":
        return _pyproject(ctx, path, text)
    if base == "Cargo.toml":
        return _cargo(ctx, path, text)
    if base == "go.mod":
        return _gomod(ctx, path, text)
    return _requirements(ctx, path, text)
