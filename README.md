# repos-agent

A terminal-resident **librarian agent** that is the single source of truth across all
repositories in your organization. Other engineers and their coding agents ask it
questions during development — "how does X work?", "where are the docs for Y?", "what's
the API for Z?" — and it answers across every mirrored repo with **cited** results.

It runs on your **existing Claude subscription** (Claude Code), not metered API billing:
the librarian is a headless `claude -p` query that reads and synthesizes across the
mirror. The librarian's operating instructions are in [CLAUDE.md](CLAUDE.md) (its system
prompt, auto-loaded whenever Claude runs in this directory).

## How it fits together

```
 .repos.input ──▶ loop.sh (sync) ──▶ .repositories/        (local mirror, gitignored)
                       │                    │
                       ▼                    │ read
                .changed.json               │
                (+ .refs.json)              │
                       │                    │
                       ▼                    │
        utils/extract/ ──▶ .knowledge/.facts/     (deterministic facts, no Claude)
                       │
          ┌────────────┼─────────────────────┐
          ▼            ▼                     ▼
   .graph/graph.db  .index/search.db   .promotion.json + promotion.md
          │            │                     │
          └────────────┼─────────────────────┘
                       ▼
   digest.sh: planner (skip | stamp | patch | full) ──▶ Claude writes prose ──▶ .knowledge/
                                                                                    │ read
   mcp/librarian_mcp.py (stdio, this machine)     mcp/librarian_http.py (HTTP+token, VM)
                       └──────────────┬──────────────────────┘
                                      ▼
            free tools (find, graph, impact, branch_status, workspace, search_code, read_*)
            ask_librarian ──▶ claude -p over the mirror and the knowledge base ──▶ cited answer
```

Two independent concerns, deliberately split:

- **Sync** keeps `.repositories/` fresh (`loop.sh`), records which refs moved in
  `.knowledge/.changed.json`, and triggers the digest for the repos that changed.
- **Answering** reads the mirror and the knowledge base on demand via an MCP server. The
  two only share the folders on disk; they never talk to each other.

Most of the knowledge base is built without Claude: extraction, the graph, the search
index and promotion status are deterministic. Claude writes only the prose sections.

## Quick start

Prerequisites: `claude` (logged in to your subscription), `git`, `tmux`, and `python3`.

```bash
# 1. one-time: list the repos you want, then sync them
bash init.sh                 # creates .repos.input on first run; edit it, then re-run
#    paste org/repo or clone URLs into .repos.input, then:
bash init.sh                 # brings the librarian up (see below)
```

`init.sh` starts **two detached tmux sessions** and prints a status summary:

| tmux session | what it is |
|---|---|
| `librarian` | sync daemon — a bash loop running `loop.sh` every 15 min |
| `librarian-http` | the remote MCP server (Streamable HTTP + bearer token) on `127.0.0.1:8008` |

Manage them:

```bash
tmux ls                      # see both sessions
tmux attach -t librarian     # watch the sync session — detach with Ctrl-b d (don't exit!)
bash mcp/watch.sh            # live view of the librarian answering questions
bash stop.sh                 # stop all librarian services
```

> Tip: re-running `init.sh` is safe — it won't double-start a session that's already up.
> Override the interval/host/port: `bash init.sh 5m`, `LIBRARIAN_PORT=9000 bash init.sh`,
> or skip the HTTP server entirely with `LIBRARIAN_NO_HTTP=1 bash init.sh`.

## Configuration

All tunable settings live in one place — [`librarian.conf`](librarian.conf) at the repo
root. Edit a value there and it applies everywhere the librarian runs: sync, cold-start
backfill, the `ask.sh` CLI, the booted session, and the MCP tools all read it. The file
is plain `KEY=value` shell with inline docs for every setting. Python modules read the
same file through `utils/conf.py`.

| Setting | Default | What it does |
|---|---|---|
| `LIBRARIAN_MODEL` | `sonnet` | Claude model the bulk backfill/digest jobs run on (`claude --model`). Alias (`sonnet`/`haiku`) or full id. Opus is never used: any opus value is downgraded to sonnet, and sonnet runs at `--effort low`. |
| `LIBRARIAN_ASK_MODEL` | `haiku` | Claude model the `ask_librarian` tool runs on at `depth=quick` and `depth=standard`. It is on another agent's critical path, so it defaults to the fastest model; raise it to `sonnet` if synthesis quality slips. |
| `LIBRARIAN_DEEP_MODEL` | `sonnet` | Model for `ask_librarian` with `depth=deep`. Never opus. |
| `LIBRARIAN_DECISIONS_MODEL` | `haiku` | Model for decision-log entries (cheaper than the map model). |
| `LIBRARIAN_SYNC_INTERVAL` | `15m` | How often the sync daemon re-syncs the mirror. (A positional arg to `init.sh` still wins.) |
| `LIBRARIAN_SYNC_CONCURRENCY` | `15` | Repos cloned/pulled in parallel by `loop.sh`. Shipped value in `librarian.conf`; `loop.sh` falls back to 8 if unset. |
| `LIBRARIAN_MIRROR_RESET_ON_DIVERGE` | `1` | After a force-push, reset the mirror clone to its upstream (`reset --hard @{u}`) instead of failing. `0` turns this off. |
| `LIBRARIAN_HOST` / `LIBRARIAN_PORT` | `127.0.0.1` / `8008` | Bind address for the remote HTTP MCP server. |
| `LIBRARIAN_ALLOWED_HOSTS` | `bgx-librarian.bikinrame.com` | `Host` headers the HTTP server accepts (comma-separated; `:*` wildcards the port). Needed behind a reverse proxy or tunnel. Empty disables the check. |
| `BACKFILL_PACE_SECONDS` | `450` | Sleep between cold-start deep-map cycles (paced around usage limits). Shipped value in `librarian.conf`; the script falls back to 7200 if unset. Lower = faster. |
| `BACKFILL_BATCH` | `20` | Repos deep-mapped per cycle. |
| `BACKFILL_STUB_BATCH` / `BACKFILL_RETRIES` | `12` / `3` | Repos per Stage A stub turn; transient-failure retries per task. |
| `BACKFILL_CONCURRENCY` | CPU cores (capped at 10) | Parallel workers within a batch. Commented out in `librarian.conf`. |
| `LIBRARIAN_ASK_TIMEOUT` | `600` | Seconds an `ask_librarian` query may run before it's killed. |
| `ASK_MAX_TURNS_QUICK` / `ASK_MAX_TURNS_STANDARD` | `8` / `20` | `claude --max-turns` for `depth=quick` / `depth=standard`. `depth=deep` has no cap. |
| `ASK_CONTEXT_MAX_CHARS` | `12000` | Size cap of the "Locate hints" pack prepended to a question. |
| `ASK_CACHE_MAX_AGE_DAYS` | `14` | Cached answers older than this are misses. |
| `LIBRARIAN_SEARCH_CAP` / `LIBRARIAN_LINE_CAP` | `50` / `300` | `search_code` caps: max matches, max chars per line. |
| `BRANCH_WATCH` | `main=main\|master;development=development\|develop\|dev;staging=staging\|stg\|uat;production=production\|prod` | Watched environments as `canonical=alias\|alias;…`. For each canonical name the first alias present on origin is tracked. |
| `BRANCH_ENV_PATTERN` | `production\|staging\|development\|dev\|release*` | Extra globs naming environment branches (full map, always tracked). |
| `BRANCH_DELTA_MAX_FILES` / `BRANCH_DELTA_MAX_LINES` | `40` / `3000` | A watched branch within both limits gets a cheap `delta` note; larger ones get a `full` map. |
| `BRANCH_MAX_AGE_DAYS` / `BRANCH_MAX_PER_REPO` | `60` / `10` | Feature branches tracked: active within N days, at most N per repo (newest first). |
| `BRANCH_RETENTION_DAYS` | `30` | How long notes for merged/deleted branches are kept before pruning. |
| `LIBRARIAN_NO_BRANCHES` | unset | Set to skip branch notes entirely. |
| `DIGEST_CONCURRENCY` | `4` | Parallel map/branch jobs in `digest.sh`. |
| `DIGEST_PATCH_MAX_FILES` | `15` | A repo map is patched (not rebuilt) only when at most this many files changed. |
| `DIGEST_PATCH_MAX_CHAIN` | `8` | Maximum consecutive patches before a full rebuild. |
| `DIGEST_FULL_MAX_AGE_DAYS` | `30` | Force a full rebuild when the last one is older than this. |
| `DIGEST_STAMP_GLOBS` | unset (built-in list) | `\|`-separated globs of non-code paths whose changes only re-stamp a map. Unset uses docs, markdown, tests, `.github/*`, lockfiles and images. |
| `WORKSPACE_AUTO_ENROLL` | `1` | `1`: members of a detected workspace are appended to `.repos.input` in an auto block. `0` turns this off. |
| `WORKSPACE_MEMORY_DIRS` | empty | Extra comma-separated memory directories to ingest (opt-in). Empty means only git-tracked memory folders inside workspace repos. |
| `WORKSPACE_MEMORY_TYPES` | `project,reference` | Memory frontmatter types that are ingested. |
| `LIBRARIAN_NO_GRAPH` | unset | Set to skip extraction and the knowledge graph (and the workspace and matcher steps). |
| `LIBRARIAN_NO_INDEX` | unset | Set to skip the search index (`.index/search.db`). |
| `LIBRARIAN_CLAUDE_BIN` | `claude` | The `claude` executable. Tests point it at a fake. |
| `LIBRARIAN_NO_CACHE` | unset | Environment only (not in `librarian.conf`). Set to `1` to bypass the answer cache for reads and writes. |

See `librarian.conf` for the full set (stub batching, service toggles, …). An
**environment variable of the same name takes precedence**, so you can override any
setting for a single run without editing the file:

```bash
LIBRARIAN_MODEL=sonnet bash utils/ask.sh "the hard cross-repo question"
BACKFILL_PACE_SECONDS=0 bash utils/backfill.sh      # one-off: build with no pacing
```

## Integrate with your Claude

There are two transports. **For local use you're already done** — pick based on where
your Claude runs:

| Your Claude runs… | Use | Setup |
|---|---|---|
| on **this machine** | stdio `librarian` | one-time `claude mcp add` (below) |
| on **another machine / a VM** | HTTP `librarian-http` + token | `claude mcp add --transport http …` (below) |

### Local — stdio (recommended on this machine)

Register the stdio server once, at **user scope** so it's available in *every* project:

```bash
claude mcp add --scope user librarian -- python3 "$(pwd)/mcp/librarian_mcp.py"
claude mcp list              # expect: librarian … ✓ Connected
```

That's it. Open `claude` in **any** repo and the librarian tools are there. Verify and
use:

```
/mcp                         # lists 'librarian' and its tools (see "The tools")
```
> "Use the librarian to find how sierra_crawler-tiktok feeds the mlops-service."

Or headless from a script / another agent:

```bash
claude -p "ask the librarian what port the tiktok crawler uses" \
  --allowedTools "mcp__librarian__ask_librarian"
```

The stdio server reads `.repositories/` and `.knowledge/` directly and spawns its own
`claude -p`, so it needs the **`librarian` sync session** running (for freshness) but
**not** the HTTP one.

### Remote — HTTP + bearer token (for a VM)

When the mirror lives on another machine, register that machine's HTTP endpoint. The
bearer token is generated once by `init.sh` and stored in `.librarian.token`:

```bash
claude mcp add --transport http librarian-remote http://YOUR_HOST:8008/mcp \
  --header "Authorization: Bearer $(cat .librarian.token)"
```

Notes:
- Register it under a **different name** (`librarian-remote`) so it doesn't collide with
  the stdio `librarian` at user scope.
- On the VM, `ask_librarian` runs `claude -p` *there*, so the VM needs `claude`
  authenticated — run `claude setup-token` on it to use your subscription.
- The token is cleartext over plain HTTP. Bind to `127.0.0.1` and front it with an HTTPS
  reverse proxy (Caddy/nginx), or reach it over an SSH tunnel/VPN. If the proxy forwards
  a public hostname, list it in `LIBRARIAN_ALLOWED_HOSTS`.

### The tools

| Tool | What it does | Cost |
|---|---|---|
| `ask_librarian(question, repos?, project?, branch?, depth?)` | synthesized, cited answer across the mirror. `depth` is `quick`, `standard` (default) or `deep` | 1 Claude turn (free, cached on an exact repeat) |
| `list_repositories()` | mirrored repos + last commit | free (filesystem) |
| `read_project_map(project)` | a project's overview and its member repos | free |
| `read_repo_map(repo?, branch?)` | a repo's map, or a branch's note | free |
| `read_repo_history(repo)` | a repo's decision log | free |
| `read_connections()` | the cross-project connection graph | free |
| `search_code(pattern, repos?, branch?, path_glob?)` | raw matches (capped at 50), via parallel `git grep`; `path_glob` narrows by path | free (`git grep`) |
| `find(query, kind?, repos?, branch?, limit?)` | full-text search over notes, symbols and paths (`kind` = `any`, `note`, `symbol`, `path`) | free (local index) |
| `graph(node, depth?, edge_types?)` | typed nodes and edges around a node (for example `repo:<name>`) | free (SQLite) |
| `impact(node, depth?)` | what depends on a node, transitively | free (SQLite) |
| `branch_status(repo?, text?)` | promotion status (development → staging → production) and which watched branches contain a commit | free (git) |
| `workspace(name?)` | a workspace's members, plans, contracts and memories; with no name, the list of workspaces | free (local files) |

`depth` on `ask_librarian` sets the work budget: `quick` runs on `LIBRARIAN_ASK_MODEL`
with `ASK_MAX_TURNS_QUICK` turns, `standard` on `LIBRARIAN_ASK_MODEL` with
`ASK_MAX_TURNS_STANDARD`, and `deep` on `LIBRARIAN_DEEP_MODEL` with no turn cap. Opus is
never used at any depth.

Agents are expected to use the free tools to discover and narrow (`find`, `graph`,
`branch_status`, `workspace`, `search_code`), then spend a Claude turn on `ask_librarian`
for synthesis. The free tools return plain text with citations and never call Claude.

### Answer cache

`ask_librarian` caches each answer under `.knowledge/.qa-cache/` (cache v2). The key is
the normalised question together with `project`, `repos`, `branch` and `depth`, so the
same question at a different depth is a different entry. A repeat of the same call is
served instantly with no Claude turn — safe to retry after a client-side timeout.

An entry never outlives its sources. Its dependencies are the `repo@branch` pairs the
answer **cites** (not the whole scope), each stored with the tip sha it had when the
answer was written. A lookup is a miss as soon as any cited branch tip has moved. Entries
also expire after `ASK_CACHE_MAX_AGE_DAYS` (14 by default), and entries in the old
format are treated as misses. Set `LIBRARIAN_NO_CACHE=1` to bypass the cache entirely.

### Branches

By default the librarian answers from each repo's **default branch** (resolved from
`origin/HEAD`, not assumed to be `main`). Pass `branch` (e.g. `production`) to
`ask_librarian`, `search_code` or `read_repo_map` to ask about another one. Branches
are read through git (`origin/<branch>`), never checked out, and answers cite
`repo@branch/path:line`. Behind that, `.knowledge/<repo>/branches/` holds a note per
tracked branch: a **full map** for environment branches, a **delta** against the
default branch for recent feature branches (see the `BRANCH_*` settings). A note's
`mode` is `full`, `delta`, `alias` (same tree as another tracked branch) or `update`.

## Workspaces

Some repositories bundle other repositories: a `sync.sh` that clones a set of services, a
`.gitmodules`, or a `repos.txt`. The librarian detects these **workspaces** and groups
their members into one project.

**Detection signals**, first match wins (at least two distinct member URLs required):

1. `.librarian-workspace.yaml` with a `members:` list (`org/repo` or git URLs). An explicit
   file wins over everything else.
2. `.gitmodules` (`url = …` lines).
3. Root-level shell files: `sync.sh` first, then other `*.sh` (bash array entries or
   `git clone <url>` lines).
4. `repos.txt` or `.repos.input`, one URL per line.

Weak signals (any shell file other than `sync.sh`, `repos.txt`, `.repos.input`) also need
at least one member whose name matches another mirrored repo, so a script that clones
unrelated third-party repos does not become a workspace. Detection reads the default
branch through `git ls-tree` and `git show` only.

**Auto-enroll.** With `WORKSPACE_AUTO_ENROLL=1`, members that are not yet in the mirror
are appended to `.repos.input` inside a marked block, so the next sync clones them:

```
# --- auto: workspace <name> ---
org/missing-service
# --- end auto: workspace <name> ---
```

Lines outside these markers are never touched. Re-running enrollment is idempotent.
Set `WORKSPACE_AUTO_ENROLL=0` to stop writing to `.repos.input`.

**Memories policy.** A workspace note ingests two kinds of material:

- **Plans and contracts** (`.librarian-workspace.yaml`, plan files, `contracts.md`, agent
  setup). These are **intent**: what is planned or agreed, not proof of what is built. The
  answers label them that way.
- **Memories.** By default only git-tracked `memory/` and `.claude/**/memory/` Markdown
  files inside workspace repos are read, and only the frontmatter types in
  `WORKSPACE_MEMORY_TYPES` (`project` and `reference` by default). `WORKSPACE_MEMORY_DIRS`
  adds extra directories, and is empty by default: local memory folders are opt-in.
  Memories are background, not fact.

A workspace produces a note at `.knowledge/<ws>/<ws>.workspace.md`, and `includes` /
`member_of` edges in the graph. Query it with the `workspace` tool.

## The knowledge vault

`.knowledge/` is generated, but it is also a ready-to-open **Obsidian vault**: every note
has a unique filename (`<repo>/<repo>.md`, `<repo>.decisions.md`, `<project>.overview.md`,
`<repo>@<branch>.md`), links are `[[wikilinks]]`, and frontmatter carries `type`/`tags`,
so graph view, backlinks and Properties show how repos, projects, branches and
cross-project edges connect. `utils/vault.py` owns all that deterministic structure
(Claude only writes prose); `bash utils/check-vault.sh` fails on duplicate names or
unresolved links and runs at the end of every digest. The `Depends on` / `Used by` blocks
and the `connections.md` edge lines are generated from the graph when it is enabled.

An older `.knowledge/` (files named `index.md`/`decisions.md`/`overview.md`) is converted
once, with no Claude turns apart from one connections pass on the next sync:

```bash
bash stop.sh                         # stop the sync loop and any backfill first
python3 utils/vault.py migrate       # idempotent; renames + rewrites links/frontmatter
bash utils/check-vault.sh
bash init.sh                         # restart; its backfill builds the branch notes (paced
                                     # like the maps) and the next digest rewrites the
                                     # connections.md edges (one Claude pass)
```

The scripts refuse to write into a legacy-layout `.knowledge/` (exit 3) so a running
sync can't mix the two layouts.

## Syncing the mirror

`loop.sh` reads `.repos.input` (one repo per line; `#` comments and blanks ignored):

```
org/repo                           # cloned over HTTPS
https://github.com/org/repo.git
git@github.com:org/repo.git        # SSH
```

Per repo it **clones** if missing and **fetches every branch** (`fetch --all --prune`, so
branches deleted upstream drop out). It fetches even when the working tree is dirty, so
the branch record stays current. It fast-forwards the checked-out branch only when the
tree is clean; a repo with uncommitted local changes is reported as `skip (dirty)` and
left alone. The bash sync loop in the `librarian` session runs this every interval.

**Watched branches.** Each `BRANCH_WATCH` environment has a canonical name and aliases
(`production=production|prod`). The first alias that exists on origin is the tracked
branch, so `prod` and `production` are the same environment. Watched branches get notes
(see [Branches](#branches)).

**Change record.** At the end of each sync `loop.sh` writes `.knowledge/.changed.json`:

```json
{"generated": "…", "repos": {"<repo>": {"<branch>": {"old": "sha|null", "new": "sha"}}},
 "empty": ["<repo>"], "failed": ["<repo>"], "reset": ["<repo>"]}
```

It lists every branch whose tip moved since the last sync. The digest planner reads it to
decide what to rebuild. The previous shas are kept in `.knowledge/.refs.json`. Repos
whose commit changed are then digested; unchanged repos cost nothing.

**Statuses.** Each repo gets one status line per sync:

| Status | Meaning |
|---|---|
| `cloned` / `pulled` | new clone, or fast-forwarded (clean tree) |
| `skip (dirty)` | uncommitted local changes; fetched, not merged |
| `empty` | the upstream has no branches yet; a network error is never reported as empty |
| `reset` | a force-push diverged the mirror clone; it was reset to upstream (`LIBRARIAN_MIRROR_RESET_ON_DIVERGE=1`) |
| `failed` | clone or fetch failed; the rest of the sync continues |

Syncing is network-bound, so repos are cloned/pulled **in parallel** — up to
`LIBRARIAN_SYNC_CONCURRENCY` at once. Raise it in [`librarian.conf`](librarian.conf)
for a big mirror on a fast connection, or lower it if you hit GitHub connection limits:

```bash
LIBRARIAN_SYNC_CONCURRENCY=16 bash loop.sh   # one-off override
```

## Observability

Every `ask_librarian` call streams Claude's real steps (each grep/read + the answer) to a
live feed. Watch it in tmux:

```bash
bash mcp/watch.sh            # tails .logs/librarian-feed.log in a tmux session
```

- `.logs/librarian-feed.log` — live trace of the librarian working
- `.logs/librarian.log` — one concise line per call (audit)
- `.logs/ledger.jsonl` — one JSON line per Claude call: kind, repo, branch, model,
  duration, turns, token usage and cost. Missing usage fields are `null`, never guessed.
  Summarise it with `python3 utils/ledger.py summary [--since ISO]`.

Both text logs are capped at 10 MB (rolled to `.log.1`) and gitignored.

## Upgrading

An existing data root is brought up to the current layout with `utils/upgrade.sh`. It is
idempotent: a second run changes no `.knowledge` content and makes no Claude call.

```bash
bash utils/upgrade.sh --dry-run     # show what would happen and the estimated backfill cost
bash utils/upgrade.sh               # back up .knowledge, then upgrade
```

| Flag | Effect |
|---|---|
| `--dry-run` | print the plan and the estimate; write nothing |
| `--force` | proceed even if a `librarian*` tmux session or a backfill runs for this root |
| `--no-backup` | do not back up `.knowledge` before upgrading |

It refuses (exit 2) while a librarian session or backfill runs for this root, so stop the
services first with `bash stop.sh`.

## Layout

```
repos-agent/
├── CLAUDE.md               # librarian agent system prompt
├── README.md               # this file
├── librarian.conf          # all settings (models, sync, backfill, digest, workspace, ask)
├── init.sh                 # boot: scaffold + start the two tmux daemons
├── loop.sh                 # sync: clone/pull every repo, write .changed.json, run digest
├── stop.sh                 # stop all librarian services
├── bench/                  # run_bench.py: answer-quality and cost benchmark (questions.txt)
├── docs/                   # design notes (branch-aware knowledge)
├── mcp/
│   ├── librarian_core.py   # shared tool logic, answer cache, depth tiers, logging, live feed
│   ├── librarian_mcp.py    # stdio MCP server (local)
│   ├── librarian_http.py   # Streamable HTTP MCP server + bearer (remote/VM)
│   ├── retrieval.py        # context pack for ask_librarian (hints, graph, promotion, similar answers)
│   ├── requirements.txt    # deps for the HTTP server (mcp, uvicorn)
│   └── watch.sh            # tmux live viewer of the answer feed
├── utils/
│   ├── ask.sh              # ask the librarian from the CLI (claude -p wrapper)
│   ├── digest.sh           # knowledge build for changed repos (--plan prints the plan, no Claude)
│   ├── backfill.sh         # paced cold-start build (stages E, A, B, C)
│   ├── upgrade.sh          # upgrade an existing data root (see Upgrading)
│   ├── planner.py          # change planner: skip | stamp | patch | full per repo
│   ├── branches.py         # watched and feature branch plan (I-2)
│   ├── promotion.py        # promotion status per repo, .promotion.json and promotion.md
│   ├── workspace.py        # workspace detection, auto-enroll, ingest
│   ├── graph.py            # knowledge graph store (SQLite)
│   ├── matcher.py          # contract matcher: producers to consumers
│   ├── index.py            # full-text search index (SQLite FTS5)
│   ├── citefix.py          # re-anchors citation line numbers from diff hunks
│   ├── citecheck.py        # validates citations
│   ├── claude_run.py       # the one wrapper for claude -p: no-Opus policy, ledgered
│   ├── ledger.py           # Claude call ledger (summary, count)
│   ├── vault.py            # deterministic Obsidian structure (notes, links, frontmatter)
│   ├── check-vault.sh      # fails on duplicate names or unresolved links
│   ├── conf.py             # Python reader for librarian.conf (env wins)
│   ├── render.py           # prompt renderer ({{VAR}} placeholders, unknown var = error)
│   ├── extract/            # deterministic fact extractors (tree, packages, deploy, env,
│   │                       #   http, messaging, sql, mcp, symbols), run as python3 -m extract
│   └── prompts/            # prompt templates for map, patch, decisions, branch, overview,
│                           #   connections and workspace notes
├── tests/                  # pytest suite on a generated fixture mirror (no network, no Claude)
├── .repos.input            # your repo list                    (hidden, gitignored)
├── .repositories/          # local mirror of org repos         (hidden, gitignored)
├── .knowledge/             # generated knowledge base          (hidden, gitignored)
│   ├── <repo>/             #   map, decisions log and branches/ per repo
│   ├── <project>/          #   project overview
│   ├── .facts/             #   extracted facts, <repo>@<slug>.json per repo@branch
│   ├── .graph/graph.db     #   knowledge graph (nodes, edges)
│   ├── .index/search.db    #   full-text search index
│   ├── .promotion.json     #   promotion data (also a block in each repo map)
│   ├── promotion.md        #   org-wide promotion report
│   ├── .changed.json       #   branch moves from the last sync, read by the planner
│   ├── .refs.json          #   previous ref shas, owned by loop.sh
│   ├── .qa-cache/          #   ask_librarian answer cache (v2)
│   └── connections.md      #   cross-project edges
├── .librarian.token        # HTTP bearer token                 (hidden, gitignored)
└── .logs/                  # audit, live feed and ledger.jsonl (gitignored)
```

## Known constraints

- **Stdlib only** for the Python in `utils/` and the stdio server. Only the HTTP server
  needs `mcp` and `uvicorn` (`mcp/requirements.txt`). No other packages are installed by
  the scripts.
- **No Opus, anywhere.** Every model setting is downgraded to sonnet if it names opus,
  and sonnet always runs at `--effort low`.
- **Patch-mode drift is bounded, not zero.** A patched repo map updates only the sections
  that changed, so `Key components`, `APIs and contracts` and `Gotchas` can drift from
  the source between rebuilds. A full rebuild is forced after `DIGEST_PATCH_MAX_CHAIN`
  consecutive patches (8) or when the last full build is older than
  `DIGEST_FULL_MAX_AGE_DAYS` (30). Check `mode` and `patch_chain` in the map frontmatter.
- **Extractors are regex and line based, not parsers.** They read literal names only:
  computed route paths, topic names built at runtime and env vars read through
  indirection are missed. Cross-file router mounts are not resolved. Symbols are capped
  at 2000 per repo@branch and 300 per file. Test files and `node_modules`, `vendor`,
  `dist`, `build` and `.venv` paths are skipped. A missed edge is a gap in the answer,
  not a false claim, so cite the source before relying on it.
- **Plans and contracts are intent.** Workspace plans and contracts describe what is
  agreed; the graph can show them as edges, but only the code proves what is built.
- **Discovery is manual** — list repos in `.repos.input` by hand (workspaces can add
  members automatically). Auto-discovery via `gh repo list <org>` is a possible later
  addition.
- **Scale ceiling** — each `ask_librarian` answer costs one Claude turn, bounded by your
  subscription rate limits. Great for personal/team use, not high-volume automation.
- **Auth & secrets** — mirroring private repos needs `gh`/SSH auth and puts source on
  disk; the HTTP token and `.repositories/` are gitignored. Keep credentials off the repo.
