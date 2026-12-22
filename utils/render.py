#!/usr/bin/env python3
"""Render a prompt template from utils/prompts/<name>.txt (I-12).

Templates use {{VAR}} placeholders (VAR = [A-Za-z_][A-Za-z0-9_]*). Rules:
  * a placeholder with no supplied value is an ERROR (nothing is guessed or blanked);
  * a supplied variable the template does not use is IGNORED, so a shell caller can pass one
    stable variable set to several templates (e.g. branch_env_full / branch_env_delta) and a
    template owner can drop a variable without touching the caller;
  * values are inserted verbatim (never re-scanned, so `{{X}}` inside a value stays literal);
  * one trailing newline of the template file is dropped (so files can end with "\\n" while
    the prompt does not).

Python:  render.render("map_full", {"NAME": "x", ...}) -> str
Shell :  python3 utils/render.py <template> KEY=VALUE [KEY=@/path/to/file] ...
         KEY=@file reads the value from a file (verbatim, for large or multi-line values).
         The rendered prompt goes to stdout without an added trailing newline, so
         PROMPT="$(python3 utils/render.py overview PROJ=x DATE=2026-01-01 MEMBER_MAPS="$m")".
         `python3 utils/render.py --vars <template>` lists the template's placeholders.
Stdlib only.
"""
import re
import sys
from pathlib import Path

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
PLACEHOLDER = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_]*)\}\}")
NAME_RE = re.compile(r"[A-Za-z0-9_]+")


class RenderError(ValueError):
    """Unknown template, malformed variable or a placeholder left without a value."""


def template_path(name):
    if not NAME_RE.fullmatch(name or ""):
        raise RenderError(f"invalid template name {name!r}")
    p = PROMPTS_DIR / f"{name}.txt"
    if not p.is_file():
        raise RenderError(f"unknown template {name!r} (expected {p})")
    return p


def load(name):
    text = template_path(name).read_text(encoding="utf-8")
    return text[:-1] if text.endswith("\n") else text


def placeholders(name):
    """Variables referenced by a template, in order of first use."""
    seen = []
    for m in PLACEHOLDER.finditer(load(name)):
        if m.group(1) not in seen:
            seen.append(m.group(1))
    return seen


def render(name, variables):
    text = load(name)
    missing = [v for v in placeholders(name) if v not in variables]
    if missing:
        raise RenderError(f"template {name!r}: no value for {', '.join(missing)}")
    return PLACEHOLDER.sub(lambda m: str(variables[m.group(1)]), text)


def _parse_assignment(arg):
    key, eq, val = arg.partition("=")
    if not eq or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
        raise RenderError(f"bad argument {arg!r}: expected KEY=VALUE or KEY=@file")
    if val.startswith("@"):
        try:
            val = Path(val[1:]).read_text(encoding="utf-8")
        except OSError as exc:
            raise RenderError(f"{key}: cannot read {val[1:]!r}: {exc}") from exc
    return key, val


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        if len(argv) == 2 and argv[0] == "--vars":
            print("\n".join(placeholders(argv[1])))
            return 0
        if not argv or argv[0].startswith("-"):
            print(__doc__, file=sys.stderr)
            return 2
        variables = dict(_parse_assignment(a) for a in argv[1:])
        sys.stdout.write(render(argv[0], variables))
        return 0
    except RenderError as exc:
        print(f"render: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
