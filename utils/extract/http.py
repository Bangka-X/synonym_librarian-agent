"""HTTP facts: server routes and outgoing HTTP client calls, regex based (no parsing library).

Routes: FastAPI/Starlette/Flask decorators, Django urls.py path()/re_path(), Express/Fastify
(`app.get('/x', h)`, `app.route('/x').get()`), NestJS `@Controller`+`@Get`, Next.js api routes by file
path (pages/api, app/**/route.ts), Go net/http `HandleFunc`, gin/echo/chi/fiber `r.GET("/x", h)`.
Clients: requests/httpx/aiohttp-style sessions, fetch/axios, Go http.Get/Post/NewRequest, with literal,
f-string, template or `BASE + "/x"` targets. A leading variable is dropped (`f"{BASE}/v1/orders"` ->
`/v1/orders`); a full URL is kept.
Router prefixes (APIRouter(prefix=), include_router(prefix=), Blueprint url_prefix, `app.use('/x', router)`,
gin `Group("/x")`) are applied best effort inside one file; cross-file mounts are not resolved.
Path params `{id}`, `:id`, `<int:id>`, `${x}`, `[id]` are normalised to `{}`. Generic paths (/health ...)
carry `generic: true`. Test files are skipped.

This module also holds the small text helpers (mask, call_args, ...) shared with its siblings."""
import re
from bisect import bisect_right

VERSION = 1

_EXT = {"py": "py", "rb": "rb", "js": "js", "jsx": "js", "mjs": "js", "cjs": "js", "ts": "ts", "tsx": "ts",
        "go": "go", "java": "java", "kt": "kt", "kts": "kt", "rs": "rs", "cs": "cs", "php": "php"}
_HTTP_LANGS = {"py", "js", "ts", "go"}
GENERIC = {"/", "/health", "/healthz", "/ping", "/metrics", "/ready", "/status", "/version", "/livez",
           "/readyz", "/live", "/liveness", "/readiness", "/robots.txt"}
_TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs", "e2e", "cypress", "__mocks__", "fixtures",
              "testdata", "mocks"}
_TEST_BASE = re.compile(r"(^test_|_test\.|\.test\.|\.spec\.|^conftest\.py$)")


# -- shared text helpers (also used by messaging, sql, mcp, symbols) ---------------------------

def lang_of(path):
    return _EXT.get(path.rsplit(".", 1)[-1].lower()) if "." in path.rsplit("/", 1)[-1] else None


def is_test(path):
    parts = path.lower().split("/")
    return any(p in _TEST_DIRS for p in parts[:-1]) or bool(_TEST_BASE.search(parts[-1]))


_T3 = '"' * 3
_PY_TOK = re.compile("(" + _T3 + "|'''" + r")[\s\S]*?(?:\1|\Z)|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|#[^\n]*")
_C_TOK = re.compile(r"//[^\n]*|/\*[\s\S]*?(?:\*/|\Z)|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|`[\s\S]*?(?:`|\Z)")
_NOT_NL = re.compile(r"[^\n]")


def mask(text, lang):
    """Same-length copy of `text` with comments (and standalone triple-quoted docstrings) blanked, so
    offsets and line numbers still match the original. Ordinary string literals are kept."""
    rx = _PY_TOK if lang in ("py", "rb") else _C_TOK
    out, last = [], 0
    for m in rx.finditer(text):
        s = m.group(0)
        blank = s.startswith(("#", "//", "/*"))
        if not blank and m.re is _PY_TOK and m.group(1):
            ls = text.rfind("\n", 0, m.start()) + 1
            blank = not text[ls:m.start()].strip()
        if blank:
            out.append(text[last:m.start()])
            out.append(_NOT_NL.sub(" ", s))
            last = m.end()
    out.append(text[last:])
    return "".join(out)


class Src:
    """Masked text plus offset -> 1-based line lookup, and a finder that skips matches inside strings."""

    def __init__(self, text, lang):
        self.raw = text
        self.text = mask(text, lang) if lang else text
        self._starts = [0] + [m.end() for m in re.finditer("\n", text)]
        rx = _PY_TOK if lang in ("py", "rb") else _C_TOK
        self._spans = [(m.start(), m.end()) for m in rx.finditer(self.text)] if lang else []
        self._span_starts = [a for a, _ in self._spans]

    def in_string(self, offset):
        i = bisect_right(self._span_starts, offset) - 1
        return i >= 0 and self._spans[i][0] < offset < self._spans[i][1]

    def find(self, rx):
        """Matches of `rx` that do not begin inside a string literal (code mentioned in strings)."""
        return (m for m in rx.finditer(self.text) if not self.in_string(m.start()))

    def ln(self, offset):
        return bisect_right(self._starts, offset)


def call_args(text, open_idx, limit=2000):
    """Text inside the parentheses opened at text[open_idx] (string aware), or None when unbalanced."""
    depth, i, n, quote = 0, open_idx, min(len(text), open_idx + limit), None
    while i < n:
        c = text[i]
        if quote:
            if c == "\\":
                i += 1
            elif c == quote or (c == "\n" and quote != "`"):
                quote = None
        elif c in "\"'`":
            quote = c
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
            if depth == 0:
                return text[open_idx + 1:i]
        i += 1
    return None


def split_top(s, sep=","):
    """Split on `sep` outside strings and brackets."""
    parts, depth, quote, cur, i = [], 0, None, [], 0
    while i < len(s):
        c = s[i]
        if quote:
            cur.append(c)
            if c == "\\" and i + 1 < len(s):
                i += 1
                cur.append(s[i])
            elif c == quote:
                quote = None
        elif c in "\"'`":
            quote = c
            cur.append(c)
        elif c in "([{":
            depth += 1
            cur.append(c)
        elif c in ")]}":
            depth -= 1
            cur.append(c)
        elif c == sep and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(c)
        i += 1
    parts.append("".join(cur))
    return [p.strip() for p in parts if p.strip()]


_KW = re.compile(r"^([A-Za-z_]\w*)\s*(?:=(?!=)|:(?!:))\s*([\s\S]*)$")


def kwarg(parts, *names):
    """Value text of the first `name=value` / `name: value` item in `parts`, else None."""
    for p in parts:
        m = _KW.match(p)
        if m and m.group(1) in names:
            return m.group(2).strip()
    return None


def positional(parts):
    return [p for p in parts if not _KW.match(p) or p.lstrip().startswith(("\"", "'", "`"))]


_LIT = re.compile(r"""^[rRbBuUfF]{0,2}("{3}|'{3}|"|'|`)([\s\S]*)\1$""")


def literal(expr):
    """(is_template, body) of a single string literal expression, else None."""
    m = _LIT.match(expr.strip())
    if not m:
        return None
    prefix = expr.strip()[:expr.strip().index(m.group(1))]
    return (m.group(1) == "`" or "f" in prefix.lower()), m.group(2)


def plain_literal(expr):
    """Body of a literal string with no interpolation, else None."""
    lit = literal(expr)
    if not lit or lit[0] and ("{" in lit[1] or "${" in lit[1]):
        return None
    return lit[1]


_STRING = re.compile(r"""[rbuf]{0,2}("{3}|'{3}|"|'|`)((?:\\.|(?!\1)[^\\])*)\1""", re.I)


def str_literals(text):
    """Bodies of every string literal in `text`."""
    return [m.group(2) for m in _STRING.finditer(text)]


# -- path normalisation -------------------------------------------------------------------------

_COLON_SEG = re.compile(r":[A-Za-z_]\w*(?:\([^)]*\))?[?*+]?")


def norm_path(p):
    """`{id}` `:id` `<int:id>` `${x}` -> `{}`; duplicate slashes collapsed."""
    p = re.sub(r"\$\{[^}]*\}", "{}", p)
    p = re.sub(r"\{[^{}]*\}", "{}", p)
    p = re.sub(r"<[^<>/]*>", "{}", p)
    p = "/".join("{}" if _COLON_SEG.fullmatch(s) else s for s in p.split("/"))
    return re.sub(r"/{2,}", "/", p)


def joinp(*parts):
    """Join path pieces with single slashes; a trailing slash of the last piece is kept."""
    out = "".join("/" + p.strip("/") for p in parts if p and p.strip() not in ("", "/"))
    if out and parts[-1] and parts[-1].endswith("/"):
        out += "/"
    return out or "/"


def url_path(target):
    m = re.match(r"https?://[^/]+(/.*)?$", target)
    return (m.group(1) or "/") if m else target


def is_generic(target):
    p = url_path(target).split("?")[0]
    p = p.rstrip("/") or "/"
    return p in GENERIC or p.rsplit("/", 1)[-1].startswith("favicon")


# -- client target extraction --------------------------------------------------------------------

def _lit_to_template(expr):
    lit = literal(expr)
    if not lit:
        return None
    s = lit[1]
    s = re.sub(r"\$\{[^}]*\}", "{}", s)
    s = re.sub(r"\{[^{}]*\}", "{}", s)
    return re.sub(r"%\([^)]*\)[sd]|%[sdvqfi]", "{}", s)


def expr_to_target(expr):
    """Client URL expression -> normalised target (`/x/{}` or full URL), or None when no literal part."""
    e = expr.strip()
    m = re.match(r"^(?:fmt\.)?Sprintf\s*\(([\s\S]*)\)$", e)
    if m:
        a = split_top(m.group(1))
        e = a[0] if a else ""
    m = re.match(r"""^([rRbBuUfF]{0,2}(?:"[^"]*"|'[^']*'))\s*(?:\.format\s*\(.*\)|%\s*[^%].*)$""", e, re.S)
    if m:
        e = m.group(1)
    pieces = []
    for p in split_top(e, "+"):
        t = _lit_to_template(p)
        pieces.append(t if t is not None else "{}")
    s = "".join(pieces)
    if not any(literal(p) for p in split_top(e, "+")):
        return None
    while s.startswith("{}"):
        s = s[2:]
    s = re.split(r"[?#]", s, 1)[0].strip()
    if " " in s or not s:
        return None
    m = re.match(r"(https?://[^/]+)(/.*)?$", s)
    if m:
        return m.group(1) + norm_path(m.group(2) or "")
    if s.startswith("/") and not s.startswith("//"):
        return norm_path(s)
    return None


# -- entry helpers ------------------------------------------------------------------------------

def _entry(ctx, file, line, **kw):
    e = {**kw, "evidence": ctx.cite(file, line)}
    key = kw.get("path") if "path" in kw else kw.get("target")
    if is_generic(key):
        e["generic"] = True
    return e


def _route(ctx, file, line, method, p):
    if not p.startswith("/"):
        p = "/" + p
    return _entry(ctx, file, line, method=method.upper(), path=norm_path(p))


def WANTS(path):
    return lang_of(path) in _HTTP_LANGS and not is_test(path)


# -- Python -------------------------------------------------------------------------------------

_PY_DEC = re.compile(r"^[ \t]*@[ \t]*([A-Za-z_][\w.]*)\.(get|post|put|delete|patch|head|options|route|api_route)[ \t]*\(", re.M)
_PY_ROUTER = re.compile(r"(\w+)\s*(?::[^=\n]+)?=\s*(?:[\w.]+\.)?(APIRouter|Blueprint|Router)\s*\(")
_PY_INCLUDE = re.compile(r"\.(include_router|register_blueprint)\s*\(")
_STARLETTE = re.compile(r"(?<![\w.])Route\s*\(")
_DJANGO = re.compile(r"(?<![\w.])(path|re_path|url)\s*\(")


def _re_to_path(rx):
    rx = re.sub(r"/\?$", "/", rx.strip().lstrip("^").rstrip("$"))
    rx = re.sub(r"\(\?P<\w+>[^()]*\)", "{}", rx)
    rx = re.sub(r"\([^()]*\)", "{}", rx)
    rx = rx.replace("\\.", ".").replace("\\/", "/")
    return None if re.search(r"[\\()\[\]*+?|^$]", rx) else rx


def _last(name):
    return name.rsplit(".", 1)[-1]


def _methods(parts, default="GET"):
    v = kwarg(parts, "methods")
    found = re.findall(r"""["']([A-Za-z]+)["']""", v) if v else []
    return found or [default]


def _py_routes(ctx, file, src):
    t, out = src.text, []
    prefix, inc = {}, {}
    for m in src.find(_PY_ROUTER):
        a = call_args(t, m.end() - 1)
        v = kwarg(split_top(a or ""), "prefix", "url_prefix")
        lit = plain_literal(v) if v else None
        if lit is not None:
            prefix[m.group(1)] = lit
    for m in src.find(_PY_INCLUDE):
        parts = split_top(call_args(t, m.end() - 1) or "")
        v = kwarg(parts, "prefix", "url_prefix")
        lit = plain_literal(v) if v else None
        if parts and lit is not None:
            inc[_last(parts[0])] = lit
    for m in src.find(_PY_DEC):
        parts = split_top(call_args(t, m.end() - 1) or "")
        pos = positional(parts)
        expr = pos[0] if pos else kwarg(parts, "path", "rule")
        p = plain_literal(expr) if expr else None
        recv = _last(m.group(1))
        if p is None or not (p.startswith("/") or (p == "" and (recv in prefix or recv in inc))):
            continue
        full = joinp(inc.get(recv), prefix.get(recv), p)
        verb = m.group(2)
        methods = _methods(parts) if verb in ("route", "api_route") else [verb]
        for meth in methods:
            out.append(_route(ctx, file, src.ln(m.start()), meth, full))
    if re.search(r"starlette|fastapi", t, re.I):
        for m in src.find(_STARLETTE):
            parts = split_top(call_args(t, m.end() - 1) or "")
            p = plain_literal(parts[0]) if parts else None
            if p and p.startswith("/"):
                for meth in _methods(parts):
                    out.append(_route(ctx, file, src.ln(m.start()), meth, p))
    if file.endswith("urls.py") or "urlpatterns" in t:
        for m in src.find(_DJANGO):
            parts = split_top(call_args(t, m.end() - 1) or "")
            if len(parts) < 2 or "include(" in parts[1]:
                continue
            lit = literal(parts[0])
            if not lit:
                continue
            body = lit[1]
            if m.group(1) != "path":
                body = _re_to_path(body)
            if body is None:
                continue
            out.append(_route(ctx, file, src.ln(m.start()), "ANY", "/" + body.lstrip("/")))
    return out


_PY_CLIENT = re.compile(r"(?<![\w.])((?:self\.)?_?[A-Za-z]\w*)\.(get|post|put|delete|patch|head|options|request)\s*\(")
_PY_CLIENT_NAME = re.compile(r"requests|httpx|aiohttp|session|client|\bhttp\b|^http_", re.I)
_NOT_CLIENT = re.compile(r"redis|cache|db|mongo|s3|boto|storage|ssm|kafka|memcache|firestore|dynamo|queue|"
                         r"pubsub|sqs|sns|grpc|rpc|spanner|bigquery|supabase|^app$|router|bucket|blob", re.I)


def _method_from_text(v, default="GET"):
    m = re.search(r"""["'`]([A-Za-z]+)["'`]""", v or "")
    return m.group(1).upper() if m else default


def _py_clients(ctx, file, src):
    t, out = src.text, []
    for m in src.find(_PY_CLIENT):
        recv = m.group(1)
        if not _PY_CLIENT_NAME.search(recv) or _NOT_CLIENT.search(recv):
            continue
        parts = split_top(call_args(t, m.end() - 1) or "")
        verb, url_idx = m.group(2), 0
        if verb == "request":
            if len(parts) < 2:
                continue
            method, url_idx = _method_from_text(parts[0]), 1
        else:
            method = verb.upper()
        expr = parts[url_idx] if len(parts) > url_idx else None
        if expr and _KW.match(expr) and not literal(expr):
            expr = kwarg(parts, "url")
        target = expr_to_target(expr) if expr else None
        if target:
            out.append(_entry(ctx, file, src.ln(m.start()), method=method, target=target))
    return out


# -- JS / TS ------------------------------------------------------------------------------------

_JS_ROUTE = re.compile(r"""(?<![\w$])([A-Za-z_$][\w$]*)\.(get|post|put|delete|patch|all|head|options)\s*"""
                       r"""\(\s*(['"`])(/[^'"`\n]*)\3\s*,""")
_JS_ROUTE_CALL = re.compile(r"""(?<![\w$])([A-Za-z_$][\w$]*)\.route\s*\(\s*(['"`])(/[^'"`\n]*)\2\s*\)""")
_JS_CHAIN = re.compile(r"\.\s*(get|post|put|delete|patch|all|head|options)\s*\(")
_JS_USE = re.compile(r"""(?<![\w$])([A-Za-z_$][\w$]*)\.use\s*\(\s*(['"`])(/[^'"`\n]*)\2\s*,\s*([A-Za-z_$][\w$.]*)\s*[,)]""")
_JS_SERVER_VAR = re.compile(r"""(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:await\s+)?(?:new\s+)?"""
                            r"""(?:express(?:\.Router)?|Router|fastify|Fastify|Hono|Elysia|Koa|restify|polka)\s*\(""")
_SERVER_NAME = re.compile(r"^(app|server|router|routes|route|fastify|api_?routes?)$|router|routes$", re.I)
_NEST_CTRL = re.compile(r"@Controller\s*\(")
_NEST_ROUTE = re.compile(r"@(Get|Post|Put|Delete|Patch|All|Head|Options)\s*\(")
_NEXT_API = re.compile(r"(?:^|/)(?:src/)?pages/api/(.+)\.(?:js|jsx|ts|tsx|mjs)$")
_NEXT_APP = re.compile(r"(?:^|/)(?:src/)?app/(?:(.*)/)?route\.(?:js|jsx|ts|tsx|mjs)$")
_NEXT_EXPORT = re.compile(r"^export\s+(?:async\s+)?(?:function|const)\s+(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\b", re.M)
_METHODS = "GET POST PUT DELETE PATCH HEAD OPTIONS".split()


def _next_seg(s):
    if re.fullmatch(r"\(.*\)|@.*", s):
        return None
    if re.fullmatch(r"\[\[?\.\.\.\w+\]\]?|\[\w+\]", s):
        return "{}"
    return s


def _next_routes(ctx, file, text):
    m = _NEXT_API.search(file)
    if m:
        segs = [_next_seg(s) for s in m.group(1).split("/")]
        segs = [s for s in segs if s]
        if segs and segs[-1] == "index":
            segs.pop()
        meths = sorted(set(re.findall(r"""req\.method\s*===?\s*['"]([A-Za-z]+)['"]""", text))) or ["ANY"]
        return [_route(ctx, file, 1, mt, joinp("/api", "/".join(segs))) for mt in meths]
    m = _NEXT_APP.search(file)
    if m:
        segs = [s for s in (_next_seg(x) for x in (m.group(1) or "").split("/")) if s]
        out = []
        for em in _NEXT_EXPORT.finditer(text):
            out.append(_route(ctx, file, text.count("\n", 0, em.start()) + 1, em.group(1), "/" + "/".join(segs)))
        return out
    return []


def _js_routes(ctx, file, src):
    t, out = src.text, []
    servers = {m.group(1) for m in src.find(_JS_SERVER_VAR)}

    def is_server(name):
        return name in servers or bool(_SERVER_NAME.search(name))

    mounts = {}
    for m in src.find(_JS_USE):
        if is_server(m.group(1)):
            mounts[m.group(4).rsplit(".", 1)[-1]] = (m.group(1), m.group(3))

    def prefix_of(name, depth=0):
        if name not in mounts or depth > 5:
            return ""
        parent, p = mounts[name]
        return joinp(prefix_of(parent, depth + 1), p)

    for m in src.find(_JS_ROUTE):
        if is_server(m.group(1)):
            meth = "ANY" if m.group(2) == "all" else m.group(2)
            out.append(_route(ctx, file, src.ln(m.start()), meth, joinp(prefix_of(m.group(1)), m.group(4))))
    for m in src.find(_JS_ROUTE_CALL):
        if not is_server(m.group(1)):
            continue
        stmt = t[m.end():m.end() + 600].split(";")[0]
        for c in _JS_CHAIN.finditer(stmt):
            meth = "ANY" if c.group(1) == "all" else c.group(1)
            out.append(_route(ctx, file, src.ln(m.start()), meth, joinp(prefix_of(m.group(1)), m.group(3))))
    if "@Controller" in t:
        ctrls = []
        for m in src.find(_NEST_CTRL):
            parts = split_top(call_args(t, m.end() - 1) or "")
            v = parts[0] if parts else ""
            if v.startswith("{"):
                v = kwarg(split_top(v.strip("{} \n"), ","), "path") or ""
            ctrls.append((m.start(), plain_literal(v) if v else ""))
        for m in src.find(_NEST_ROUTE):
            prev = [c for c in ctrls if c[0] < m.start()]
            if not prev or prev[-1][1] is None:
                continue
            parts = split_top(call_args(t, m.end() - 1) or "")
            sub = plain_literal(parts[0]) if parts else ""
            if sub is None:
                continue
            meth = "ANY" if m.group(1) == "All" else m.group(1)
            out.append(_route(ctx, file, src.ln(m.start()), meth, joinp(prev[-1][1], sub)))
    return out, servers


_JS_FETCH = re.compile(r"(?<![\w$.])(?:window\.|globalThis\.)?\$?fetch\s*\(")
_JS_CLIENT = re.compile(r"(?<![\w$])(?:this\.)?(\$?axios|ky|got|superagent|\$?http|httpClient|apiClient|client|instance|api"
                        r"|request)\.(get|post|put|patch|delete|head|options|request)\s*(?:<[^>()]*>)?\s*\(")
_JS_AXIOS_OBJ = re.compile(r"(?<![\w$.])axios\s*\(\s*\{")


def _js_clients(ctx, file, src, servers):
    t, out = src.text, []
    for m in src.find(_JS_FETCH):
        parts = split_top(call_args(t, m.end() - 1) or "")
        target = expr_to_target(parts[0]) if parts else None
        if target:
            opts = ",".join(parts[1:])
            mm = re.search(r"""method\s*:\s*['"`]([A-Za-z]+)['"`]""", opts)
            out.append(_entry(ctx, file, src.ln(m.start()), method=(mm.group(1) if mm else "GET").upper(),
                              target=target))
    for m in src.find(_JS_CLIENT):
        if m.group(1) in servers:
            continue
        parts = split_top(call_args(t, m.end() - 1) or "")
        if m.group(2) == "request":
            obj = split_top(parts[0].strip().strip("{}"), ",") if parts and parts[0].lstrip().startswith("{") else []
            u = kwarg(obj, "url")
            target = expr_to_target(u) if u else None
            method = _method_from_text(kwarg(obj, "method"))
        else:
            target = expr_to_target(parts[0]) if parts else None
            method = m.group(2).upper()
        if target:
            out.append(_entry(ctx, file, src.ln(m.start()), method=method, target=target))
    for m in src.find(_JS_AXIOS_OBJ):
        obj = split_top((call_args(t, m.end() - 2) or "").strip().strip("{}"), ",")
        u = kwarg(obj, "url")
        target = expr_to_target(u) if u else None
        if target:
            out.append(_entry(ctx, file, src.ln(m.start()), method=_method_from_text(kwarg(obj, "method")),
                              target=target))
    return out


# -- Go -----------------------------------------------------------------------------------------

_GO_HANDLE = re.compile(r"""(?<![\w])(\w+)\.(HandleFunc|Handle)\s*\(\s*"([^"\n]*)\"""")
_GO_VERB = re.compile(r"""(?<![\w])(\w+)\.(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS|Get|Post|Put|Delete|Patch|Head|Options|Any|ANY)\s*"""
                      r"""\(\s*"(/[^"\n]*)\"""")
_GO_METHOD = re.compile(r"""(?<![\w])(\w+)\.Method\s*\(\s*"([A-Za-z]+)"\s*,\s*"(/[^"\n]*)\"""")
_GO_GROUP = re.compile(r"""(\w+)\s*:?=\s*(\w+)\.Group\s*\(\s*"(/?[^"\n]*)\"""")
_GO_NOT_ROUTER = {"http", "client", "resty", "req", "rc", "c", "ctx", "cl", "httpClient", "hc"}
_GO_CLIENT = re.compile(r"""(?<![\w])http\.(Get|Post|Head|PostForm)\s*\(""")
_GO_CLIENT_OBJ = re.compile(r"""(?<![\w])(\w*[cC]lient\w*)\.(Get|Post|Head|PostForm)\s*\(""")
_GO_REQ = re.compile(r"""(?<![\w])http\.NewRequest(?:WithContext)?\s*\(""")


def _go_routes(ctx, file, src):
    t, out = src.text, []
    groups = {}
    for m in src.find(_GO_GROUP):
        groups[m.group(1)] = joinp(groups.get(m.group(2)), m.group(3))
    for m in src.find(_GO_HANDLE):
        pat = m.group(3).strip()
        meth, _, rest = pat.rpartition(" ")
        if meth and not re.fullmatch(r"[A-Z]+", meth):
            continue
        if not rest.startswith("/"):
            continue
        rest = re.sub(r"\{[^{}]*\}", "{}", rest).replace("{}/{}", "{}")
        tail = t[m.end():m.end() + 200].split("\n")[0]
        mm = re.search(r"""\.Methods\(\s*"([A-Za-z]+)\"""", tail)
        out.append(_route(ctx, file, src.ln(m.start()), meth or (mm.group(1) if mm else "ANY"),
                          joinp(groups.get(m.group(1)), rest)))
    for m in src.find(_GO_VERB):
        if m.group(1) in _GO_NOT_ROUTER:
            continue
        meth = "ANY" if m.group(2).lower() == "any" else m.group(2)
        out.append(_route(ctx, file, src.ln(m.start()), meth, joinp(groups.get(m.group(1)), m.group(3))))
    for m in src.find(_GO_METHOD):
        out.append(_route(ctx, file, src.ln(m.start()), m.group(2), joinp(groups.get(m.group(1)), m.group(3))))
    return out


def _go_clients(ctx, file, src):
    t, out = src.text, []
    for rx in (_GO_CLIENT, _GO_CLIENT_OBJ):
        for m in src.find(rx):
            parts = split_top(call_args(t, m.end() - 1) or "")
            if rx is _GO_CLIENT_OBJ and parts and parts[0] in ("ctx",):
                parts = parts[1:]
            target = expr_to_target(parts[0]) if parts else None
            verb = m.group(m.lastindex)
            if target:
                out.append(_entry(ctx, file, src.ln(m.start()), method="POST" if verb == "PostForm" else verb.upper(),
                                  target=target))
    for m in src.find(_GO_REQ):
        parts = split_top(call_args(t, m.end() - 1) or "")
        if parts and parts[0] in ("ctx", "context.Background()", "context.TODO()", "r.Context()"):
            parts = parts[1:]
        if len(parts) < 2:
            continue
        mm = re.fullmatch(r"""http\.Method(\w+)|"([A-Za-z]+)\"""", parts[0])
        if not mm:
            continue
        target = expr_to_target(parts[1])
        if target:
            out.append(_entry(ctx, file, src.ln(m.start()), method=(mm.group(1) or mm.group(2)).upper(),
                              target=target))
    return out


# -- entry point --------------------------------------------------------------------------------

def scan(ctx, path, text):
    lang = lang_of(path)
    routes, clients = [], []
    if lang == "py":
        src = Src(text, lang)
        routes, clients = _py_routes(ctx, path, src), _py_clients(ctx, path, src)
    elif lang in ("js", "ts"):
        src = Src(text, lang)
        routes, servers = _js_routes(ctx, path, src)
        routes += _next_routes(ctx, path, src.text)
        clients = _js_clients(ctx, path, src, servers)
    elif lang == "go":
        src = Src(text, lang)
        routes, clients = _go_routes(ctx, path, src), _go_clients(ctx, path, src)
    return {"routes": routes, "http_clients": clients}
