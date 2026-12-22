"""Symbol facts: top-level definitions per language by regex -> {name, kind, path, line}.
Languages: py, js/ts, go, java, kt, rs, rb. kind is function | class | const. Only declarations at the
start of a line are taken (methods nested in classes are not), private `_name` Python symbols and test
files are skipped.

Cap: MAX_SYMBOLS (2000) per repo@branch. A scan() call sees one file, so the budget lives on the Ctx
(files arrive in sorted path order, lines in order); each file is also capped at MAX_PER_FILE so one
generated file cannot use the whole budget. Entries of cached (unchanged) files are not counted."""
import re

from .http import Src, is_test, lang_of

VERSION = 1

MAX_SYMBOLS = 2000
MAX_PER_FILE = 300
_LANGS = {"py", "js", "ts", "go", "java", "kt", "rs", "rb"}


def WANTS(path):
    return lang_of(path) in _LANGS and not is_test(path) and not path.endswith(".d.ts")


def _R(p):
    return re.compile(p, re.M)


# (regex, kind, group index of the name) per language, matched against comment-masked text.
_RULES = {
    "py": [(_R(r"^(?:async\s+)?def\s+([A-Za-z]\w*)"), "function"),
           (_R(r"^class\s+([A-Za-z]\w*)"), "class"),
           (_R(r"^([A-Z][A-Z0-9_]{1,})\s*(?::[^=\n]+)?=(?!=)"), "const")],
    "js": [(_R(r"^(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)"), "function"),
           (_R(r"^(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)"), "class"),
           (_R(r"^(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=\n]+)?=\s*(?:async\s*)?"
               r"(?:\([^)\n]*\)|[A-Za-z_$][\w$]*)\s*(?::[^=\n]+)?=>"), "function"),
           (_R(r"^(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=\n]+)?=\s*(?:async\s+)?function\b"), "function"),
           (_R(r"^export\s+(?:const|let|var)\s+([A-Za-z_$][\w$]*)"), "const"),
           (_R(r"^const\s+([A-Z][A-Z0-9_]{1,})\s*(?::[^=\n]+)?="), "const"),
           (_R(r"^(?:export\s+)?(?:default\s+)?(?:interface|enum|(?:const\s+)?enum)\s+([A-Za-z_$][\w$]*)"), "class")],
    "go": [(_R(r"^func\s+(?:\(\s*\w*\s*\*?\s*(\w+)(?:\[[^\]]*\])?\s*\)\s*)?([A-Za-z_]\w*)"), "function"),
           (_R(r"^type\s+([A-Za-z_]\w*)\s+(?:struct|interface)\b"), "class"),
           (_R(r"^(?:const|var)\s+([A-Za-z_]\w*)\b"), "const")],
    "java": [(_R(r"^(?:(?:public|protected|private|abstract|final|static|sealed|non-sealed)\s+)*"
                 r"(?:class|interface|enum|record)\s+([A-Za-z_]\w*)"), "class")],
    "kt": [(_R(r"^(?:(?:public|private|internal|protected|abstract|open|data|sealed|enum|inline|suspend)\s+)*"
               r"(?:class|interface|object)\s+([A-Za-z_]\w*)"), "class"),
           (_R(r"^(?:(?:public|private|internal|inline|suspend|tailrec|operator)\s+)*fun\s+(?:<[^>]*>\s*)?(?:[\w.]+\.)?([A-Za-z_]\w*)"), "function"),
           (_R(r"^(?:(?:public|private|internal)\s+)?const\s+val\s+([A-Za-z_]\w*)"), "const")],
    "rs": [(_R(r"^(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+([A-Za-z_]\w*)"), "function"),
           (_R(r"^(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait)\s+([A-Za-z_]\w*)"), "class"),
           (_R(r"^(?:pub(?:\([^)]*\))?\s+)?(?:const|static)\s+([A-Z_][A-Z0-9_]*)\s*:"), "const")],
    "rb": [(_R(r"^def\s+(?:self\.)?([A-Za-z_]\w*[?!]?)"), "function"),
           (_R(r"^ {0,2}(?:class|module)\s+([A-Z]\w*)"), "class"),
           (_R(r"^([A-Z][A-Z0-9_]{1,})\s*="), "const")],
}
_RULES["ts"] = _RULES["js"]


def scan(ctx, path, text):
    lang = lang_of(path)
    src = Src(text, lang)
    found = {}
    for rx, kind in _RULES[lang]:
        for m in rx.finditer(src.text):
            name = m.group(m.lastindex)
            if lang == "go" and kind == "function":
                if name == "init" and not m.group(1):
                    continue
                if m.group(1) and m.group(2):
                    name = f"{m.group(1)}.{m.group(2)}"
                else:
                    name = m.group(2)
            if name.startswith("_") and lang == "py":
                continue
            line = src.ln(m.start())
            found.setdefault((line, name), kind)       # first rule wins (function before const)
    out = [{"name": n, "kind": k, "path": path, "line": ln} for (ln, n), k in sorted(found.items())]
    out = out[:MAX_PER_FILE]
    used = getattr(ctx, "_symbols_used", 0)
    out = out[:max(0, MAX_SYMBOLS - used)]
    ctx._symbols_used = used + len(out)
    return {"symbols": out}
