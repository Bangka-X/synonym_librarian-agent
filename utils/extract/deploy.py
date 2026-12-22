"""Deploy facts, line/regex based (no yaml library).
docker-compose*: services {name, port}, images built (build + image:) or deployed (image: only).
GitHub Actions: images built by docker/build-push-action `tags:`, `docker build -t`, `docker push`.
k8s / helm / kustomize yaml: `image: x:tag` and helm `image:\\n repository: x` -> images.deploys.
Procfile: one service per process type.
Image names are registry-less repository paths without tag or digest (acme/api)."""
import re

VERSION = 1

_COMPOSE = re.compile(r"(docker-)?compose[\w.\-]*\.ya?ml|docker-compose[\w.\-]*\.ya?ml")
_WORKFLOW = re.compile(r"\.github/workflows/[^/]+\.ya?ml")
_K8S_DIRS = {"k8s", ".k8s", "kubernetes", "helm", "charts", "chart", "manifests", "deploy",
             "deployment", "deployments", "kustomize", "argocd", "gitops"}


def _base(path):
    return path.rsplit("/", 1)[-1]


def _is_k8s(path):
    parts = path.split("/")
    return (_base(path).endswith((".yaml", ".yml")) and any(p in _K8S_DIRS for p in parts[:-1])) or \
        bool(re.fullmatch(r"(deployment|values)[\w.\-]*\.ya?ml", _base(path)))


def WANTS(path):
    return (_base(path) == "Procfile" or bool(_COMPOSE.fullmatch(_base(path)))
            or bool(_WORKFLOW.fullmatch(path)) or _is_k8s(path))


def image_name(ref):
    """Registry-less repository path of an image reference, or None when unresolvable."""
    ref = ref.strip().strip("'\"")
    if not ref:
        return None
    ref = ref.split("@", 1)[0]
    last = ref.rsplit("/", 1)[-1]
    if ":" in last:   # a templated tag (`:${{ github.sha }}`) does not hide the repository
        ref = ref[:len(ref) - len(last)] + last.split(":", 1)[0]
    if "$" in ref or "{" in ref or "}" in ref or " " in ref:
        return None
    parts = ref.split("/")
    if len(parts) > 1 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
        parts = parts[1:]
    name = "/".join(parts)
    return name if re.fullmatch(r"[a-z0-9][a-z0-9._/\-]*", name) else None


def _clean(line):
    return re.sub(r"\s+#.*$", "", line.rstrip())


def _indent(s):
    return len(s) - len(s.lstrip())


def _port(spec):
    """Container port of a compose `ports:`/`expose:` item ('8080:80', '127.0.0.1:80:80/tcp', '80')."""
    spec = str(spec).strip().strip("'\"-").strip().strip("'\"").split("/")[0]
    last = spec.split(":")[-1]
    m = re.match(r"\d+", last)
    return int(m.group()) if m else 0


def _compose(ctx, path, text):
    builds, deploys, services = [], [], []
    in_services, svc_indent, cur, mode, mode_indent = False, None, None, None, 0
    for i, raw in enumerate(text.splitlines(), 1):
        s = _clean(raw)
        if not s.strip():
            continue
        ind = _indent(s)
        if ind == 0:
            in_services, svc_indent, cur, mode = s.startswith("services:"), None, None, None
            continue
        if not in_services:
            continue
        if svc_indent is None:
            svc_indent = ind
        body = s.strip()
        if ind == svc_indent and body.endswith(":"):
            cur = {"name": body[:-1].strip("'\""), "line": i, "image": None, "build": False, "port": 0}
            services.append(cur)
            mode = None
            continue
        if cur is None:
            continue
        if mode and ind > mode_indent and body.startswith("-"):
            if not cur["port"]:
                cur["port"] = _port(body[1:])
            continue
        mode = None
        m = re.match(r"(image|build|ports|expose)\s*:\s*(.*)$", body)
        if ind > svc_indent and m:
            key, val = m.groups()
            if key == "image":
                cur["image"] = (image_name(val), i)
            elif key == "build":
                cur["build"] = True
            elif not val and key in ("ports", "expose"):
                mode, mode_indent = key, ind
            elif val.startswith("[") and not cur["port"]:
                items = [x for x in val.strip("[]").split(",") if x.strip()]
                cur["port"] = _port(items[0]) if items else 0
    for svc in services:
        img = svc["image"]
        if img and img[0]:
            (builds if svc["build"] else deploys).append({"name": img[0], "evidence": ctx.cite(path, img[1])})
    return {"images": {"builds": builds, "deploys": deploys},
            "services": [{"name": s["name"], "port": s["port"], "evidence": ctx.cite(path, s["line"])}
                         for s in services]}


def _workflow(ctx, path, text):
    lines = text.splitlines()
    builds = []

    def add(ref, i):
        n = image_name(ref)
        if n:
            builds.append({"name": n, "evidence": ctx.cite(path, i)})

    in_action = False
    tags_indent = None
    for i, raw in enumerate(lines, 1):
        s = _clean(raw)
        body = s.strip()
        if re.match(r"-\s*(name|uses|run)\s*:", body):    # a new step starts
            in_action, tags_indent = False, None
        if "docker/build-push-action" in body:
            in_action = True
        if tags_indent is not None:
            if body and _indent(s) > tags_indent:
                add(body.lstrip("- ").strip(), i)
                continue
            tags_indent = None
        if in_action:
            m = re.match(r"tags\s*:\s*(.*)$", body)
            if m:
                val = m.group(1).strip()
                if val in ("|", ">", "|-", ">-", ""):
                    tags_indent = _indent(s)
                else:
                    for t in val.split(","):
                        add(t, i)
        m = re.search(r"docker\s+push\s+(\S+)", body)
        if m:
            add(m.group(1), i)
        m = re.search(r"docker\s+(?:buildx\s+)?build\b.*?\s(?:-t|--tag)[\s=](\S+)", body)
        if m:
            add(m.group(1), i)
    return {"images": {"builds": builds, "deploys": []}}


def _k8s(ctx, path, text):
    deploys, lines = [], text.splitlines()

    def add(ref, i):
        n = image_name(ref)
        if n:
            deploys.append({"name": n, "evidence": ctx.cite(path, i)})

    for i, raw in enumerate(lines, 1):
        s = _clean(raw)
        m = re.match(r"\s*(?:-\s+)?image\s*:\s*(\S.*)$", s)
        if m:
            add(m.group(1), i)
            continue
        m = re.match(r"\s*repository\s*:\s*(\S+)\s*$", s)
        if m and any(re.match(r"\s*\w*[iI]mage\s*:\s*$", _clean(p)) for p in lines[max(0, i - 3):i - 1]):
            add(m.group(1), i)
    return {"images": {"builds": [], "deploys": deploys}}


def _procfile(ctx, path, text):
    out = []
    for i, raw in enumerate(text.splitlines(), 1):
        m = re.match(r"([A-Za-z][\w\-]*)\s*:\s*(.+)$", raw.strip())
        if m:
            pm = re.search(r"(?:--port|-p)[ =](\d+)", m.group(2))
            out.append({"name": m.group(1), "port": int(pm.group(1)) if pm else 0,
                        "evidence": ctx.cite(path, i)})
    return {"services": out}


def scan(ctx, path, text):
    base = _base(path)
    if base == "Procfile":
        return _procfile(ctx, path, text)
    if _COMPOSE.fullmatch(base):
        return _compose(ctx, path, text)
    if _WORKFLOW.fullmatch(path):
        return _workflow(ctx, path, text)
    return _k8s(ctx, path, text)
