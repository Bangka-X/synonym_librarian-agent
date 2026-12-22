"""SLA-11 tests: extractors II (http, messaging, sql, mcp, symbols).

Fixture expectations come from tests/fixtures/build_mirror.py; framework snippets go straight through
module.scan(); the goldens in tests/fixtures/facts/*_code.json were produced by the extractor and then
reviewed by hand against the fixture content (only the code-fact sections are stored).
"""
import importlib
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
UTILS = REPO / "utils"
FACTS_DIR = Path(__file__).resolve().parent / "fixtures" / "facts"
sys.path.insert(0, str(UTILS))

CODE_KEYS = ["routes", "http_clients", "topics", "tables", "mcp_servers", "symbols"]


def tree_state(*dirs):
    out = {}
    for d in dirs:
        for p in sorted(Path(d).rglob("*")) if Path(d).exists() else []:
            if p.is_file():
                out[str(p)] = (p.stat().st_size, p.stat().st_mtime_ns)
    return out


@pytest.fixture(autouse=True)
def code_repo_untouched():
    """No test in this file may write runtime data into the code repo."""
    watched = [REPO / ".logs", REPO / ".knowledge", REPO / ".repositories"]
    before = tree_state(*watched)
    yield
    assert tree_state(*watched) == before, "a test wrote into the code repo"


@pytest.fixture
def ex(mirror):
    import vault
    importlib.reload(vault)
    import extract
    return extract


@pytest.fixture
def ctx():
    import extract
    return extract.Ctx("r", "main", "main", "0" * 40)


def run(mod, ctx, path, text):
    import extract
    return getattr(extract, mod).scan(ctx, path, text)


def routes(ctx, path, text):
    return [(r["method"], r["path"]) for r in run("http", ctx, path, text)["routes"]]


def clients(ctx, path, text):
    return [(c["method"], c["target"]) for c in run("http", ctx, path, text)["http_clients"]]


def topics(ctx, path, text):
    t = run("messaging", ctx, path, text)["topics"]
    return ([(e["system"], e["name"]) for e in t["publish"]], [(e["system"], e["name"]) for e in t["subscribe"]])


def tables(ctx, path, text):
    return sorted((t["name"], t["op"]) for t in run("sql", ctx, path, text)["tables"])


def add_branch(mirror, repo, branch, files, start="origin/main"):
    wd = mirror.work / repo
    mirror.git(wd, "fetch", "-q", "origin")
    mirror.git(wd, "checkout", "-q", "-B", branch, start)
    mirror._commit(repo, files, f"scratch {branch}")
    mirror._push(repo, branch, force=True)
    mirror.git(mirror.repositories / repo, "fetch", "-q", "origin")


def evidences(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "evidence":
                yield v
            else:
                yield from evidences(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from evidences(v)


# -- fixture expectations ----------------------------------------------------------------------

def test_sla11_fixture_alpha_api_facts_with_exact_lines(mirror, ex):
    """SLA-11: alpha_api routes, topic publish, table ddl and symbols are found with exact lines; /health is generic."""
    f = ex.extract("alpha_api")
    assert f["routes"] == [
        {"method": "GET", "path": "/health", "evidence": "alpha_api/app/main.py:6", "generic": True},
        {"method": "POST", "path": "/v1/orders", "evidence": "alpha_api/app/orders.py:8"}]
    assert f["topics"]["publish"] == [{"name": "orders.created", "system": "generic",
                                       "evidence": "alpha_api/app/orders.py:10"}]
    assert f["topics"]["subscribe"] == []
    assert f["tables"] == [{"name": "orders", "op": "ddl", "evidence": "alpha_api/migrations/001_create_orders.sql:1"}]
    assert {(s["name"], s["path"], s["line"], s["kind"]) for s in f["symbols"]} == {
        ("publish", "app/bus.py", 1, "function"), ("health", "app/main.py", 7, "function"),
        ("create_order", "app/orders.py", 9, "function")}
    assert f["http_clients"] == [] and f["mcp_servers"] == []
    print("alpha_api:", len(f["routes"]), "routes,", len(f["symbols"]), "symbols")


def test_sla11_fixture_alpha_api_development_branch(mirror, ex):
    """SLA-11: development branch adds refund topic, list_orders symbol and the 002 ALTER TABLE as ddl, with @branch evidence."""
    f = ex.extract("alpha_api", "development")
    assert [(t["name"], t["evidence"]) for t in f["topics"]["publish"]] == [
        ("orders.created", "alpha_api@development/app/orders.py:10"),
        ("orders.refunded", "alpha_api@development/app/refunds.py:5")]
    assert f["tables"] == [
        {"name": "orders", "op": "ddl", "evidence": "alpha_api@development/migrations/001_create_orders.sql:1"},
        {"name": "orders", "op": "ddl", "evidence": "alpha_api@development/migrations/002_add_status.sql:1"}]
    assert ("list_orders", 14) in {(s["name"], s["line"]) for s in f["symbols"]}


def test_sla11_fixture_alpha_worker_and_beta_web(mirror, ex):
    """SLA-11: worker subscribes orders.created and POSTs /v1/orders (f-string leading variable dropped); beta_web fetch is POST."""
    w = ex.extract("alpha_worker")
    assert w["topics"]["subscribe"] == [{"name": "orders.created", "system": "generic",
                                         "evidence": "alpha_worker/worker/consumer.py:6"}]
    assert w["http_clients"] == [{"method": "POST", "target": "/v1/orders", "evidence": "alpha_worker/worker/consumer.py:8"}]
    assert w["routes"] == []
    for branch, prefix in (("production", "beta_web"), ("main", "beta_web@main")):
        b = ex.extract("beta_web", branch)
        assert b["routes"] == [{"method": "GET", "path": "/health", "evidence": f"{prefix}/server.js:4", "generic": True}]
        assert b["http_clients"] == [{"method": "POST", "target": "/v1/orders", "evidence": f"{prefix}/src/client.js:2"}]
    d = ex.extract("beta_web", "dev")
    assert [c["target"] for c in d["http_clients"]] == ["/v1/orders"]
    print("worker/beta_web facts ok on production, main, dev")


def test_sla11_golden_alpha_api_and_alpha_worker(mirror, ex):
    """SLA-11: code-fact sections of alpha_api and alpha_worker match the reviewed golden files."""
    for repo in ("alpha_api", "alpha_worker"):
        f = ex.extract(repo)
        golden = json.loads((FACTS_DIR / f"{repo}_code.json").read_text())
        assert {k: f[k] for k in CODE_KEYS} == golden
        print(repo, "golden match:", {k: len(golden[k]) if k != "topics" else sum(map(len, golden[k].values()))
                                     for k in CODE_KEYS})


def test_sla11_every_evidence_resolves_through_citecheck(mirror, ex):
    """SLA-11: every evidence string of every fixture repo/branch resolves via citecheck."""
    import citecheck
    total = 0
    for repo, branches in (("alpha_api", [None, "development"]), ("alpha_worker", [None]), ("beta_web", [None, "main", "dev"])):
        for br in branches:
            f = ex.extract(repo, br)
            ev = list(evidences(f))
            rep = citecheck.check("\n".join(ev), mirror.root)
            bad = [r for r in rep["results"] if not r["valid"]]
            assert not bad, bad
            total += rep["total"]
    assert total >= 20
    print(total, "citations all valid")


def test_sla11_incremental_cache_keeps_code_facts(mirror, ex):
    """SLA-11: a second run re-reads no blobs and returns identical code facts."""
    first = ex.extract("alpha_api")
    ex.write_facts(first)
    second = ex.extract("alpha_api")
    assert ex.STATS["blobs_read"] == 0
    assert {k: first[k] for k in CODE_KEYS} == {k: second[k] for k in CODE_KEYS}


def test_sla11_test_files_and_excluded_paths_yield_nothing(mirror, ex):
    """SLA-11: files under tests/ and node_modules never produce routes, clients or symbols."""
    add_branch(mirror, "alpha_api", "scratch", {
        "tests/test_x.py": '@router.get("/only-in-test")\ndef t():\n    pass\n',
        "node_modules/a/index.js": "app.get('/leak', h)\n"})
    f = ex.extract("alpha_api", "scratch")
    assert all("only-in-test" not in r["path"] and "leak" not in r["path"] for r in f["routes"])
    assert all(not s["path"].startswith(("tests/", "node_modules/")) for s in f["symbols"])


# -- http: routes ------------------------------------------------------------------------------

def test_sla11_fastapi_prefixes_and_normalisation(ctx):
    """SLA-11: APIRouter(prefix=) and include_router(prefix=) are joined; {id:path} -> {}."""
    src = ('from fastapi import APIRouter, FastAPI\n'
           'app = FastAPI()\n'
           'router = APIRouter(prefix="/v1")\n'
           'app.include_router(router, prefix="/api")\n'
           '@router.get("/orders/{order_id}")\n'
           'def g(): ...\n'
           '@router.delete("/files/{p:path}")\n'
           'def d(): ...\n'
           '@app.put("/x")\n'
           'def p(): ...\n')
    assert routes(ctx, "app/a.py", src) == [("GET", "/api/v1/orders/{}"), ("DELETE", "/api/v1/files/{}"), ("PUT", "/x")]


def test_sla11_flask_methods_blueprint_and_angle_params(ctx):
    """SLA-11: Flask route() fans out over methods=, Blueprint url_prefix applies, <int:id> -> {}."""
    src = ('bp = Blueprint("b", __name__, url_prefix="/api")\n'
           '@bp.route("/items/<int:item_id>", methods=["GET", "POST"])\n'
           'def items(item_id): ...\n'
           '@app.route("/plain")\n'
           'def plain(): ...\n')
    assert routes(ctx, "app.py", src) == [("GET", "/api/items/{}"), ("POST", "/api/items/{}"), ("GET", "/plain")]


def test_sla11_django_path_and_re_path(ctx):
    """SLA-11: Django path()/re_path() become ANY routes; include() mounts and unconvertible regexes are skipped."""
    src = ('urlpatterns = [\n'
           '    path("orders/<int:pk>/", views.detail),\n'
           '    re_path(r"^legacy/(?P<slug>[\\w-]+)/$", views.legacy),\n'
           '    path("api/", include("api.urls")),\n'
           '    re_path(r"^a(b|c)+x*$", views.weird),\n'
           ']\n')
    assert routes(ctx, "shop/urls.py", src) == [("ANY", "/orders/{}/"), ("ANY", "/legacy/{}/")]


def test_sla11_express_params_prefix_chain_and_non_servers(ctx):
    """SLA-11: Express :id -> {}, app.use('/x', router) prefix, app.route().get(); map.get('/x') is not a route."""
    src = ("const express = require('express');\nconst app = express();\nconst r = express.Router();\n"
           "r.get('/users/:id', h);\n"
           "app.use('/api', r);\n"
           "app.route('/things').get(h).post(h);\n"
           "const cache = new Map();\ncache.get('/not/a/route', 1);\n")
    assert routes(ctx, "server.js", src) == [("get".upper(), "/api/users/{}"), ("GET", "/things"), ("POST", "/things")]


def test_sla11_nest_controller(ctx):
    """SLA-11: Nest @Controller prefix + @Get(':id') -> /orders/{}; bare @Post() is the controller path."""
    src = ("@Controller('orders')\nexport class C {\n  @Get(':id')\n  one() {}\n  @Post()\n  create() {}\n}\n")
    assert routes(ctx, "src/c.controller.ts", src) == [("GET", "/orders/{}"), ("POST", "/orders")]


def test_sla11_next_api_routes_by_file_path(ctx):
    """SLA-11: pages/api and app/**/route.ts files become routes from their path; [id] -> {}."""
    assert routes(ctx, "pages/api/users/[id].ts", "export default function h(req,res){}") == [("ANY", "/api/users/{}")]
    assert routes(ctx, "src/pages/api/index.js", "module.exports = (req, res) => {}") == [("ANY", "/api")]
    src = "export async function GET() {}\nexport const POST = async () => {}\n"
    assert routes(ctx, "app/api/orders/[id]/route.ts", src) == [("GET", "/api/orders/{}"), ("POST", "/api/orders/{}")]
    assert routes(ctx, "app/(shop)/cart/route.ts", "export function GET() {}") == [("GET", "/cart")]


def test_sla11_go_net_http_gin_and_chi(ctx):
    """SLA-11: Go 1.22 'METHOD /path' patterns, gin groups, chi verbs and gorilla .Methods(); http.Get is not a route."""
    src = ('mux.HandleFunc("GET /items/{id}", h)\n'
           'http.HandleFunc("/healthz", h)\n'
           'v1 := r.Group("/v1")\n'
           'v1.POST("/orders/:id", h)\n'
           'cr.Get("/ping", h)\n'
           'gm.HandleFunc("/g", h).Methods("PUT")\n'
           'resp, _ := http.Get("/relative")\n')
    assert routes(ctx, "main.go", src) == [("GET", "/items/{}"), ("ANY", "/healthz"), ("PUT", "/g"),
                                           ("POST", "/v1/orders/{}"), ("GET", "/ping")]


def test_sla11_generic_flag_set_for_health_like_paths_only(ctx):
    """SLA-11: /, /health, /healthz, /ping, /metrics, /ready, /status, /version, favicon are generic; /v1/health is not."""
    paths = ["/", "/health", "/healthz", "/ping", "/metrics", "/ready", "/status", "/version", "/favicon.ico", "/v1/orders", "/orders/status"]
    src = "".join(f'@app.get("{p}")\ndef f{i}(): ...\n' for i, p in enumerate(paths))
    got = {r["path"]: r.get("generic", False) for r in run("http", ctx, "a.py", src)["routes"]}
    assert [p for p, g in got.items() if g] == paths[:9]
    assert not got["/v1/orders"] and not got["/orders/status"]


def test_sla11_false_positive_guards_http(ctx):
    """SLA-11: comments, docstrings, plain strings and non-route receivers produce no routes or clients."""
    py = ('"""\n@app.get("/in-docstring")\n"""\n'
          '# @app.get("/in-comment")\n'
          'x = "@app.get(\'/in-string\')"\n'
          'cache.get("/not-a-client")\n'
          'redis_client.get("/redis/key")\n'
          'import requests\n# requests.get("http://commented.example/x")\n')
    assert routes(ctx, "m.py", py) == [] and clients(ctx, "m.py", py) == []
    js = ("// app.get('/commented', h)\n/* app.post('/block', h) */\nconst s = \"app.get('/str', h)\";\n"
          "const m = new Map(); m.get('/x');\n")
    assert routes(ctx, "m.js", js) == [] and clients(ctx, "m.js", js) == []
    import extract
    assert not extract.http.WANTS("tests/test_a.py") and not extract.http.WANTS("src/a.spec.ts") and extract.http.WANTS("src/a.ts")


# -- http: clients -----------------------------------------------------------------------------

def test_sla11_python_clients_literal_fstring_and_urls(ctx):
    """SLA-11: requests/httpx/session calls; leading variable dropped, full URL kept, query stripped, {} for params."""
    src = ('import requests, httpx\n'
           'requests.get("http://svc.internal/v1/items?x=1")\n'
           'requests.post(f"{BASE}/v1/orders/{oid}/pay", json={})\n'
           'httpx.put(BASE_URL + "/v2/things")\n'
           'self.session.delete("/v1/s/%s" % sid)\n'
           'requests.request("PATCH", f"{API}/p/{x}")\n'
           'requests.get(url)\n'
           'requests.get(f"{BASE}")\n'
           'requests.get("relative/no/slash")\n')
    assert clients(ctx, "c.py", src) == [("GET", "http://svc.internal/v1/items"), ("POST", "/v1/orders/{}/pay"),
                                         ("PUT", "/v2/things"), ("DELETE", "/v1/s/{}"), ("PATCH", "/p/{}")]


def test_sla11_js_clients_fetch_axios_templates(ctx):
    """SLA-11: fetch defaults to GET unless method: in the options; axios verbs/object form; ${x} -> {}; leading ${BASE} dropped."""
    src = ("fetch('/a');\n"
           "fetch(`${BASE}/b/${id}`, { method: 'DELETE' });\n"
           "axios.get(`/c/${x}`);\n"
           "axios({ url: '/d', method: 'post' });\n"
           "this.http.get<Order[]>('/e');\n"
           "fetch(url);\n")
    assert clients(ctx, "c.ts", src) == [("GET", "/a"), ("DELETE", "/b/{}"), ("GET", "/c/{}"), ("GET", "/e"), ("POST", "/d")]


def test_sla11_go_clients(ctx):
    """SLA-11: http.Get/Post, client.Get and NewRequest with Sprintf and http.MethodX."""
    src = ('http.Get("http://a.internal/x")\n'
           'http.Post(fmt.Sprintf("%s/v1/y/%d", base, id), "application/json", nil)\n'
           'req, _ := http.NewRequest(http.MethodPut, base+"/z", nil)\n'
           'req2, _ := http.NewRequestWithContext(ctx, "DELETE", "/w", nil)\n')
    assert clients(ctx, "c.go", src) == [("GET", "http://a.internal/x"), ("POST", "/v1/y/{}"), ("PUT", "/z"), ("DELETE", "/w")]


def test_sla11_client_generic_flag(ctx):
    """SLA-11: a client call to /health is flagged generic, even through a full URL."""
    got = run("http", ctx, "c.py", 'import requests\nrequests.get("http://x.internal/health")\n')["http_clients"]
    assert got[0].get("generic") is True


# -- messaging ---------------------------------------------------------------------------------

def test_sla11_kafka(ctx):
    """SLA-11: producer.send/produce, consumer.subscribe lists, KafkaConsumer topics, kafkajs objects, @KafkaListener."""
    py = ('producer.send("orders", b"x")\nself.producer.produce(topic="pay", value=b"")\n'
          'consumer.subscribe(["a.b", "cc"])\nconsumer = KafkaConsumer("in1", "in2", bootstrap_servers="x")\n')
    pub, sub = topics(ctx, "k.py", py)
    assert pub == [("kafka", "orders"), ("kafka", "pay")]
    assert sub == [("kafka", "a.b"), ("kafka", "cc"), ("kafka", "in1"), ("kafka", "in2")]
    js = "await producer.send({ topic: 'evt', messages: [] });\nawait consumer.subscribe({ topic: 'in', fromBeginning: true });\n"
    assert topics(ctx, "k.js", js) == ([("kafka", "evt")], [("kafka", "in")])
    java = '@KafkaListener(topics = {"t1", "t2"})\nvoid on(String s) {}\nnew ProducerRecord<String,String>("out", "v");\n'
    pub, sub = topics(ctx, "K.java", java)
    assert sub == [("kafka", "t1"), ("kafka", "t2")] and pub == [("kafka", "out")]


def test_sla11_rabbitmq_pika(ctx):
    """SLA-11: basic_publish routing_key -> publish; basic_consume/queue_declare -> subscribe (names only, no variables)."""
    src = ('import pika\nch.basic_publish(exchange="", routing_key="jobs", body=b"")\n'
           'ch.queue_declare(queue="jobs")\nch.basic_consume(queue="results", on_message_callback=cb)\n'
           'ch.basic_publish(exchange="", routing_key=name, body=b"")\n')
    assert topics(ctx, "r.py", src) == ([("rabbitmq", "jobs")], [("rabbitmq", "jobs"), ("rabbitmq", "results")])


def test_sla11_redis_celery_pubsub_nats(ctx):
    """SLA-11: redis publish/subscribe/xadd/xreadgroup, celery task names + send_task, Pub/Sub paths, NATS."""
    red = ('import redis\nr.publish("chan", "m")\np.subscribe("c1", "c2")\nr.xadd("stream:a", {"k": 1})\n'
           'r.xreadgroup("g", "c", {"stream:b": ">"})\n')
    assert topics(ctx, "r.py", red) == ([("redis", "chan"), ("redis", "stream:a")],
                                        [("redis", "c1"), ("redis", "c2"), ("redis", "stream:b")])
    cel = ('from celery import shared_task\n@shared_task(name="billing.charge")\ndef charge(): ...\n'
           '@app.task\ndef plain(): ...\napp.send_task("mail.send", args=[])\n')
    assert topics(ctx, "t.py", cel) == ([("celery", "mail.send")], [("celery", "billing.charge"), ("celery", "plain")])
    ps = ('from google.cloud import pubsub_v1\nt = pub.topic_path(PROJECT, "orders")\n'
          's = sub.subscription_path(PROJECT, "orders-sub")\nX = "projects/p/topics/direct"\n')
    pub, sub = topics(ctx, "p.py", ps)
    assert sorted(pub) == [("pubsub", "direct"), ("pubsub", "orders")] and sub == [("pubsub", "orders-sub")]
    nats = 'import nats\nawait nc.publish("a.b", b"")\nawait nc.subscribe("c.d", cb=h)\n'
    assert topics(ctx, "n.py", nats) == ([("nats", "a.b")], [("nats", "c.d")])


def test_sla11_generic_publish_subscribe_and_guards(ctx):
    """SLA-11: publish("name") and @subscribe("name") are system generic; variables, comments and RxJS subscribe() are ignored."""
    src = ('bus.publish("a.created", p)\n@subscribe("a.created")\ndef h(): ...\n'
           'bus.publish(topic_var, p)\n# bus.publish("commented", p)\nobs.subscribe(cb)\n'
           'def publish(topic, payload): ...\n')
    assert topics(ctx, "b.py", src) == ([("generic", "a.created")], [("generic", "a.created")])
    pub, sub = topics(ctx, "x.py", 'import redis\nr.publish("rc", 1)\n')
    assert pub == [("redis", "rc")]       # claimed by redis, not duplicated as generic


# -- sql ---------------------------------------------------------------------------------------

def test_sla11_sql_files_ddl_and_comments(ctx):
    """SLA-11: CREATE/ALTER/DROP TABLE in .sql are ddl (schema dropped, lower-cased); comments and ON UPDATE CASCADE ignored."""
    src = ("-- CREATE TABLE ghost (id int);\n"
           "CREATE TABLE IF NOT EXISTS public.Orders (\n  id int REFERENCES users(id) ON UPDATE CASCADE ON DELETE SET NULL\n);\n"
           "/* DROP TABLE hidden; */\nALTER TABLE orders ADD COLUMN s text;\n"
           "INSERT INTO audit (a) VALUES (1);\nUPDATE audit SET a = 2;\n")
    assert tables(ctx, "migrations/1.sql", src) == [("audit", "write"), ("audit", "write"), ("orders", "ddl"), ("orders", "ddl")]
    lines = [t["evidence"] for t in run("sql", ctx, "migrations/1.sql", src)["tables"]]
    assert "r/migrations/1.sql:2" in lines and "r/migrations/1.sql:6" in lines


def test_sla11_orm_declarations(ctx):
    """SLA-11: __tablename__, Table(), db_table, op.create_table, knex createTable, @Entity, GORM TableName are ddl."""
    py = ('class A(Base):\n    __tablename__ = "accounts"\nt = Table("events", metadata, Column("id"))\n'
          'class M:\n    class Meta:\n        db_table = "legacy_m"\nop.create_table("alembic_t", sa.Column("id"))\n')
    assert tables(ctx, "m.py", py) == [("accounts", "ddl"), ("alembic_t", "ddl"), ("events", "ddl"), ("legacy_m", "ddl")]
    js = "await knex.schema.createTable('k_users', t => {});\n@Entity('typeorm_t')\nclass X {}\n"
    assert tables(ctx, "m.ts", js) == [("k_users", "ddl"), ("typeorm_t", "ddl")]
    go = 'func (Order) TableName() string { return "orders_go" }\n'
    assert tables(ctx, "m.go", go) == [("orders_go", "ddl")]


def test_sla11_raw_sql_in_strings_only(ctx):
    """SLA-11: FROM/JOIN -> read, INSERT/UPDATE/DELETE -> write inside SQL-looking literals; CTEs, stoplist, prose and comments ignored."""
    py = ('q = "SELECT a FROM orders o JOIN items i ON i.oid = o.id WHERE o.x = %s"\n'
          'w = """\n    INSERT INTO ledger (a) VALUES (%s)\n"""\n'
          'u = "UPDATE accounts SET a = 1 WHERE id = $1"\n'
          'd = "DELETE FROM sessions WHERE x < 1"\n'
          'c = "WITH t AS (SELECT 1) SELECT * FROM t JOIN real_t r ON 1=1"\n'
          'n = "SELECT 1 FROM dual"\n'
          'e = "SELECT EXTRACT(year FROM created_at) FROM events WHERE 1=1"\n'
          '# "SELECT * FROM commented WHERE 1"\n'
          'p = "Select an item from the list"\n'
          'import os  # from os import path\n')
    assert tables(ctx, "q.py", py) == [("accounts", "write"), ("events", "read"), ("items", "read"), ("ledger", "write"),
                                       ("orders", "read"), ("real_t", "read"), ("sessions", "write")]
    ev = {(t["name"], t["evidence"]) for t in run("sql", ctx, "q.py", py)["tables"]}
    assert ("ledger", "r/q.py:3") in ev and ("orders", "r/q.py:1") in ev


# -- mcp ---------------------------------------------------------------------------------------

def test_sla11_mcp_servers(ctx):
    """SLA-11: FastMCP("x"), a name constant, Server("y") with mcp import, new McpServer({name}), Go NewMCPServer, .mcp.json keys."""
    import extract
    py = 'from mcp.server.fastmcp import FastMCP\nNAME = "Knowledge Base"\nmcp = FastMCP(NAME)\nother = FastMCP(name="two")\n'
    assert [(m["name"], m["evidence"]) for m in run("mcp", ctx, "app.py", py)["mcp_servers"]] == [
        ("Knowledge Base", "r/app.py:3"), ("two", "r/app.py:4")]
    assert run("mcp", ctx, "s.py", 'import uvicorn\nserver = uvicorn.Server(config)\nServer("nope")\n')["mcp_servers"] == []
    assert [m["name"] for m in run("mcp", ctx, "s.py", 'from mcp.server import Server\napp = Server("srv")\n')["mcp_servers"]] == ["srv"]
    js = 'import {McpServer} from "@modelcontextprotocol/sdk";\nconst s = new McpServer({ name: "js-mcp", version: "1" });\n'
    assert [m["name"] for m in run("mcp", ctx, "s.ts", js)["mcp_servers"]] == ["js-mcp"]
    go = 'import "github.com/mark3labs/mcp-go/server"\ns := server.NewMCPServer("go-mcp", "1.0")\n'
    assert [m["name"] for m in run("mcp", ctx, "m.go", go)["mcp_servers"]] == ["go-mcp"]
    cfg = '{\n  "mcpServers": {\n    "librarian": {"url": "x"},\n    "other": {"command": "y"}\n  }\n}\n'
    assert run("mcp", ctx, ".mcp.json", cfg)["mcp_servers"] == [
        {"name": "librarian", "evidence": "r/.mcp.json:3"}, {"name": "other", "evidence": "r/.mcp.json:4"}]
    assert extract.mcp.WANTS(".mcp.json") and extract.mcp.WANTS("a/mcp.json") and not extract.mcp.WANTS("package.json")


# -- symbols -----------------------------------------------------------------------------------

def syms(ctx, path, text):
    return [(s["name"], s["kind"], s["line"]) for s in run("symbols", ctx, path, text)["symbols"]]


def test_sla11_symbols_per_language(ctx):
    """SLA-11: top-level def/class/function/const/export per language; nested, private and commented ones are skipped."""
    assert syms(ctx, "a.py", 'MAX = 3\nclass A:\n    def m(self): ...\nasync def go(): ...\ndef _hidden(): ...\n# def commented(): ...\n') == [
        ("MAX", "const", 1), ("A", "class", 2), ("go", "function", 4)]
    assert syms(ctx, "a.ts", 'export const f = (x) => x;\nexport function g() {}\nclass K {}\nexport interface I {}\n'
                'export const LIMIT = 5;\nconst local = 1;\n// function nope() {}\n') == [
        ("f", "function", 1), ("g", "function", 2), ("K", "class", 3), ("I", "class", 4), ("LIMIT", "const", 5)]
    assert syms(ctx, "a.go", 'package x\nfunc Main() {}\nfunc (s *Srv) Run() {}\ntype Srv struct {}\nconst Max = 1\n') == [
        ("Main", "function", 2), ("Srv.Run", "function", 3), ("Srv", "class", 4), ("Max", "const", 5)]
    assert syms(ctx, "A.java", 'public class Svc {\n  void m() {}\n}\ninterface Port {}\n') == [("Svc", "class", 1), ("Port", "class", 4)]
    assert syms(ctx, "a.kt", 'data class P(val a: Int)\nfun run() {}\nconst val K = 1\n') == [
        ("P", "class", 1), ("run", "function", 2), ("K", "const", 3)]
    assert syms(ctx, "a.rs", 'pub struct S;\npub async fn go() {}\nconst MAX: u32 = 1;\nfn private() {}\n') == [
        ("S", "class", 1), ("go", "function", 2), ("MAX", "const", 3), ("private", "function", 4)]
    assert syms(ctx, "a.rb", 'class Svc\n  def m; end\nend\ndef helper; end\nLIMIT = 1\n') == [
        ("Svc", "class", 1), ("helper", "function", 4), ("LIMIT", "const", 5)]


def test_sla11_symbols_cap_per_repo_branch(mirror, ex):
    """SLA-11: no more than 2000 symbols per repo@branch, taken in path order, same result on every run."""
    files = {f"gen/m{i:02d}.py": "".join(f"def f{i}_{j}(): ...\n" for j in range(300)) for i in range(12)}
    add_branch(mirror, "alpha_common", "many", files)
    f1 = ex.extract("alpha_common", "many")
    assert len(f1["symbols"]) == 2000
    first_paths = sorted({s["path"] for s in f1["symbols"] if s["path"].startswith("gen/")})
    assert first_paths[0] == "gen/m00.py" and first_paths[-1] == "gen/m06.py"      # 6*300 = 1800 + 200 of m06 ... plus package files
    f2 = ex.extract("alpha_common", "many")
    assert f1["symbols"] == f2["symbols"]
    print("symbols:", len(f1["symbols"]), "files:", first_paths[0], "..", first_paths[-1])


def test_sla11_symbol_cap_enforced_after_merge_ordered_by_path_line():
    import extract
    facts = extract.empty_facts("r")
    facts["symbols"] = [{"name": f"f{i}", "kind": "function", "path": f"p{i % 7}.py", "line": i} for i in range(2600)]
    extract._finalize(facts)
    syms = facts["symbols"]
    print(len(syms), syms[0], syms[-1])
    assert len(syms) == 2000
    assert syms == sorted(syms, key=lambda e: (e["path"], e["line"], e["name"]))
