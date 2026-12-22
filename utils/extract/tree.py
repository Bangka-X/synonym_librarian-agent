"""Tree facts from the file list alone (no content read): top dirs, file count, languages and
well-known entrypoints."""
import posixpath
from collections import Counter

VERSION = 1

_ENTRY_NAMES = {
    "main.py": "python entrypoint", "app.py": "python app module", "manage.py": "Django management script",
    "wsgi.py": "WSGI entrypoint", "asgi.py": "ASGI entrypoint",
    "server.js": "node server", "index.js": "node entrypoint", "server.ts": "node server",
    "main.ts": "typescript entrypoint", "main.go": "go entrypoint", "Procfile": "process declarations",
}


def WANTS(path):
    return False


def _entrypoint_why(path):
    parts = path.split("/")
    name = parts[-1]
    if len(parts) == 3 and parts[0] == "cmd" and name == "main.go":
        return f"go command {parts[1]}"
    if len(parts) > 2:      # only the root and one directory down, to keep src/**/index.js out
        return None
    if name == "Dockerfile" or name.startswith("Dockerfile."):
        return "container image definition"
    return _ENTRY_NAMES.get(name)


def scan_tree(ctx, entries):
    top, langs, eps = set(), Counter(), []
    for path, _blob, _size in entries:
        if "/" in path:
            top.add(path.split("/", 1)[0])
        base = path.rsplit("/", 1)[-1]
        ext = "" if base.startswith(".") else posixpath.splitext(base)[1].lstrip(".").lower()
        if ext:   # dotfiles (.env.local, .env.example, ...) never become a "language" 
            langs[ext] += 1
        why = _entrypoint_why(path)
        if why:
            eps.append({"path": path, "why": why})
    return {"tree": {"top_dirs": sorted(top), "file_count": len(entries),
                     "languages": dict(sorted(langs.items()))},
            "entrypoints": sorted(eps, key=lambda e: e["path"])}
