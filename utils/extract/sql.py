"""Table facts: {name, op read|write|ddl, evidence}.
DDL: `CREATE/ALTER/DROP TABLE` in .sql files, ORM declarations (`__tablename__`, Django `db_table`,
SQLAlchemy `Table("x")`, Alembic `op.create_table`, Knex `createTable`, TypeORM `@Entity("x")`,
Sequelize `tableName`, JPA `@Table(name=)`, GORM `TableName()`, Rails `create_table`, Diesel `table!`).
Raw SQL: `FROM x` / `JOIN x` (read), `INSERT INTO x` / `UPDATE x` / `DELETE FROM x` (write) found
only inside string literals of code files, and only in literals that look like SQL (uppercase keywords,
or lowercase with WHERE/JOIN/LIMIT/ORDER BY/GROUP BY/`select *`/placeholders). Schema prefixes are dropped,
names are lower-cased, placeholders and a stoplist (dual, select, set, values, ...) are ignored."""
import re

from .http import Src, is_test, lang_of

VERSION = 1

_CODE = {"py", "js", "ts", "go", "java", "kt", "rb", "rs", "cs", "php"}
STOPLIST = {"dual", "select", "set", "values", "lateral", "unnest", "generate_series", "table", "only", "if",
            "exists", "the", "a", "an", "each", "all", "any", "where", "as", "on", "using", "into", "from",
            "this", "that", "new", "old", "now", "json_each", "jsonb_each", "information_schema", "pg_catalog",
            "sysdate", "null", "true", "false", "case", "when", "then", "else", "end", "with", "temp",
            "temporary", "unlogged", "tablename", "table_name", "your_table", "my_table", "table1", "table2"}
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
_NAME = r"""(?:[`"\[]?[A-Za-z_][\w$]*[`"\]]?\.){0,2}[`"\[]?([A-Za-z_][\w$]*)[`"\]]?(?![\w$.])"""


def WANTS(path):
    return path.lower().endswith(".sql") or (lang_of(path) in _CODE and not is_test(path))


def _clean(n):
    n = n.lower()
    return n if _IDENT.match(n) and n not in STOPLIST and not n.startswith("pg_") else None


_DDL = re.compile(r"\b(?:CREATE(?:\s+OR\s+REPLACE)?(?:\s+(?:TEMP|TEMPORARY|UNLOGGED|VIRTUAL))?\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?"
                  r"|ALTER\s+TABLE(?:\s+IF\s+EXISTS)?(?:\s+ONLY)?|DROP\s+TABLE(?:\s+IF\s+EXISTS)?|TRUNCATE(?:\s+TABLE)?)"
                  r"\s+" + _NAME, re.I)
_WRITE = re.compile(r"\b(?:INSERT\s+(?:OR\s+\w+\s+)?INTO|DELETE\s+FROM)\s+" + _NAME + r"|\bUPDATE(?:\s+ONLY)?\s+" + _NAME
                    + r"(?:\s+(?:AS\s+)?\w+)?\s+SET\b", re.I)
_READ = re.compile(r"\b(?:FROM|JOIN)\s+" + _NAME + r"(?!\s*\()", re.I)
_CTE = re.compile(r"\b(\w+)\s+AS\s*(?:(?:NOT\s+)?MATERIALIZED\s*)?\(", re.I)
_NOT_FROM = re.compile(r"(?:EXTRACT|SUBSTRING|TRIM|OVERLAY|POSITION)\s*\([^()]*$|(?:DISTINCT|DELETE)\s+$", re.I)

_ORM = [
    (re.compile(r"""__tablename__\s*=\s*["'](\w+)["']"""), "ddl"),
    (re.compile(r"""\bdb_table\s*=\s*["'](\w+)["']"""), "ddl"),
    (re.compile(r"""(?<![\w.])Table\s*\(\s*["'](\w+)["']\s*,"""), "ddl"),
    (re.compile(r"""\bop\.(?:create_table|drop_table|add_column|drop_column|alter_column|create_index|rename_table)\s*\(\s*(?:["'][\w]+["']\s*,\s*)?["'](\w+)["']""", re.S), "ddl"),
    (re.compile(r"""\bop\.create_table\s*\(\s*["'](\w+)["']"""), "ddl"),
    (re.compile(r"""\.schema\.(?:createTable|createTableIfNotExists|dropTable|dropTableIfExists|alterTable|table)\s*\(\s*['"`](\w+)['"`]"""), "ddl"),
    (re.compile(r"""@Entity\s*\(\s*(?:\{\s*name\s*:\s*)?['"](\w+)['"]"""), "ddl"),
    (re.compile(r"""\btableName\s*:\s*['"](\w+)['"]"""), "ddl"),
    (re.compile(r"""\.define\s*\(\s*['"](\w+)['"]\s*,\s*\{"""), "ddl"),
    (re.compile(r"""@Table\s*\(\s*(?:[^)]*?\b)?name\s*=\s*"(\w+)\""""), "ddl"),
    (re.compile(r"""@@map\s*\(\s*"(\w+)\""""), "ddl"),
    (re.compile(r"""TableName\s*\(\s*\)\s*string\s*\{\s*return\s*"(\w+)\""""), "ddl"),
    (re.compile(r"""\bcreate_table\s*\(?\s*[:"'](\w+)"""), "ddl"),
    (re.compile(r"""\btable!\s*\{\s*(\w+)\s*\("""), "ddl"),
]

_STR_TOK = re.compile(r"""("{3}|'{3})[\s\S]*?(?:\1|\Z)|`[\s\S]*?(?:`|\Z)|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'""")
_SQLISH = [
    re.compile(r"INSERT\s+(?:OR\s+\w+\s+)?INTO\s+\S+\s*(?:\(|VALUES|SELECT|DEFAULT|\$|%|\?|:)", re.I),
    re.compile(r"UPDATE\s+(?:ONLY\s+)?\S+\s+SET\s+\w+\s*=", re.I),
    re.compile(r"DELETE\s+FROM\s+\S+", re.I),
    re.compile(r"(?:CREATE|ALTER|DROP)\s+TABLE\s", re.I),
]
_SELECT = re.compile(r"\bSELECT\b[\s\S]{1,2000}?\bFROM\b", re.I)
_SELECT_UP = re.compile(r"\bSELECT\b[\s\S]{1,2000}?\bFROM\b")
_EXTRA = re.compile(r"\b(?:where|join|limit|order\s+by|group\s+by|having|union)\b|select\s+\*|\$\d|%s|\?|:\w+|\{", re.I)


def _looks_sql(chunk):
    if any(rx.search(chunk) for rx in _SQLISH):
        return True
    if _SELECT_UP.search(chunk):
        return True
    return bool(_SELECT.search(chunk) and _EXTRA.search(chunk))


def _tables_in_sql(chunk, base_off, src, add, ctes=frozenset()):
    """Report each table reference of an SQL snippet (offsets relative to the file via base_off)."""
    ctes = {c.lower() for c in _CTE.findall(chunk)} | ctes
    for rx, op in ((_DDL, "ddl"), (_WRITE, "write"), (_READ, "read")):
        for m in rx.finditer(chunk):
            if op == "read" and _NOT_FROM.search(chunk[max(0, m.start() - 60):m.start()] + " "):
                continue
            kw = m.group(0).split(None, 1)[0]
            if op == "read" and kw.islower() and not re.search(r"\bselect\b", chunk[:m.start()], re.I):
                continue    # prose such as "match from context"
            name = _clean(m.group(m.lastindex))
            if name and not (op == "read" and name in ctes):
                add(name, op, src.ln(base_off + m.start()))


def _scan_sql_file(src, add):
    t = re.sub(r"--[^\n]*", lambda m: " " * len(m.group(0)), src.raw)
    t = re.sub(r"/\*[\s\S]*?\*/", lambda m: re.sub(r"[^\n]", " ", m.group(0)), t)
    _tables_in_sql(t, 0, src, add)


def scan(ctx, path, text):
    out, seen = [], set()

    def add(name, op, line):
        if (name, op, line) not in seen:
            seen.add((name, op, line))
            out.append({"name": name, "op": op, "evidence": ctx.cite(path, line)})

    if path.lower().endswith(".sql"):
        _scan_sql_file(Src(text, None), add)
        return {"tables": out}
    lang = lang_of(path)
    src = Src(text, lang)
    t = src.text
    for rx, op in _ORM:
        for m in rx.finditer(t):
            name = _clean(m.group(1))
            if name:
                add(name, op, src.ln(m.start()))
    chunks = [m for m in _STR_TOK.finditer(t) if len(m.group(0)) > 6]
    ctes = {c.lower() for m in chunks for c in _CTE.findall(m.group(0))}    # CTEs may span adjacent literals
    for m in chunks:
        if _looks_sql(m.group(0)):
            _tables_in_sql(m.group(0), m.start(), src, add, ctes)
    return {"tables": out}
