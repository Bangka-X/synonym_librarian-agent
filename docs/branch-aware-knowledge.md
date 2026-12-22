# Branch-aware knowledge

Status: implemented in the working tree, not yet cut over to the live `.knowledge/` (see "Cutover") · Created: 2026-10-30

## Goal

Let the librarian answer questions about branches other than the default one, with
branch-qualified citations, without multiplying the cost of the knowledge build.

**End state:** `.knowledge/` opens as an Obsidian vault where graph view, backlinks and
Properties show how repos, projects, branches and cross-project edges connect. The
librarian (CLI/MCP) must keep working on the same files. See "Obsidian vault" below —
it is a requirement on every phase, not a separate feature.

Today only the mirror's checked-out branch is mapped: `utils/digest.sh:127` stamps one
HEAD sha per repo, and `decisions.md` is a single linear log (`old_sha..sha`).

## Survey of the mirror (2026-10-30)

Measured from `origin/*` refs in `.repositories/` (110 repos mirrored; `.repos.input` lists 142).

- 555 remote refs; 104 are the `origin/HEAD` artifact, so ~451 real branches.
- 105 of 110 repos have more than one branch. Max: sierra-sml-dashboard-monorepo (34), ismaya-crm (25), echo-campaigner-backend (22).
- **Environment branches dominate.** `production` (59), `development` (32), `staging` (18), `dev` (6), `release` (3): 118 refs across 73 repos. They are long-lived and diverge from main (e.g. echo-executor-script-lab: production 54 ahead; echo-executor-backend: main 53 ahead of production).
- **Feature branches**: 142 `feat|fix|chore/*` refs, 79 touched in the last 60 days.
- **Cross-repo feature names are rare**: only 15 feature-like names appear in 2+ repos (max 4, `feat/trend-monitoring`). Many follow `<kind>/c-NNN-<env>` ticket patterns.
- **The default branch is not always `main`**: 92 main, 10 production, 4 master, 2 development, 1 main-v2, 1 init/data-sources-repo. The mirror's HEAD is therefore not a uniform baseline.

## Design decisions

1. **Environment branches get a full map; feature branches get a delta.**
   Env branches are what people actually ask about ("what's deployed in prod?"), and they
   diverge too far from main for a diff summary to be enough.
   Feature branches get a delta against the baseline.
2. **Baseline = the repo's default branch**, resolved from `origin/HEAD`, not hard-coded `main`.
3. **Read branches through git, never check them out.** Use `git show`, `git grep`,
   `git diff base...origin/<branch>`. No worktrees, so the mirror stays read-only (CLAUDE.md).
4. **Do not mix branch facts into `connections.md` or `<project>/overview.md`.**
   They stay baseline-only. Branch-specific edges live in the branch files.
5. **Cross-repo grouping is by shared name, secondarily by shared changed contract.**
   Name matching alone covers few branches (see survey), so contract overlap is the more useful signal.

## Obsidian vault (requirement)

Audit of the current `.knowledge/` (2026-10-30), opened as a vault:

- **Works already:** 406 relative markdown links (`[map](repo/index.md)`, `../proj/overview.md`) resolve in Obsidian graph/backlinks. Frontmatter (`repo`, `project`, `commit`, `summary`) shows as Properties.
- **Problem 1 — identical node names.** Graph view and link autocomplete label nodes by filename: 111 nodes are called `index`, 110 `decisions`, 13 `overview`. The graph is unreadable and wikilinks are ambiguous. Branch files would add dozens more `production`/`staging`/`development`.
- **Problem 2 — the cross-project graph has no edges.** `connections.md` describes integrations in prose; its roster and edges mention projects/repos by name, not as links. So the most important relationships are invisible in graph view. Repo maps have no "depends on / used by" section either.
- **Problem 3 — nothing to filter or colour by.** No `type`, `tags`, or `aliases`, so the graph can't be grouped (repo vs project vs branch vs decision log).

Fixes, applied to existing files and to everything new:

1. **Unique, self-describing filenames.** `<repo>/index.md` → `<repo>/<repo>.md`; `<repo>/decisions.md` → `<repo>/<repo>.decisions.md`; `<proj>/overview.md` → `<proj>/<proj>.overview.md`; `<repo>/branches/<slug>.md` → `<repo>/branches/<repo>@<slug>.md`. Top-level `index.md` and `connections.md` are unique and stay. Cost: the old names are hard-coded in `CLAUDE.md` (4 refs), `mcp/librarian_core.py` (8), `utils/backfill.sh` (8) and `utils/digest.sh` (24); all must change in one migration (Phase 0).
2. **Wikilinks with a path and an alias** for every generated link: `[[ai-bangka-database/ai-bangka-database|ai-bangka-database]]`. Unique filenames make the short form `[[ai-bangka-database]]` safe too. Prefer the short form in generated text; it survives folder moves. Stop generating `[x](../y/overview.md)`.
3. **Real edges in `connections.md`.** Every integration edge becomes a line `[[repoA]] → [[repoB]] — mechanism (contract)`, and the roster links each project (`[[sierra.overview|sierra]]`). Each repo map gets a generated `## Connections` section (`Depends on:` / `Used by:`) derived from the same edges, so backlinks work in both directions.
4. **Frontmatter schema** on every file: `type: repo-map | decisions | project-overview | connections | branch | branch-group`, `repo`, `project`, `tags: [repo, project/<proj>]` (branch files add `branch/env` or `branch/feature`, `status/<status>`), `aliases: [<short name>]`, plus the existing `commit`/`indexed`/`summary`. Obsidian tag-based graph filters and Properties/Bases views then work.
5. **Branch notes link up and sideways:** `base: "[[repo]]"` and a body link to the project group note; env-branch maps link to the baseline map. Frontmatter links use quoted wikilinks so they show in graph view and backlinks.
6. **Citations stay plain text** (`repo/path:line`, `repo@branch/path:line`), not links: sources live in `.repositories/`, outside the vault, and would otherwise show as unresolved links. Do not link to `.repositories/`.
7. **Vault hygiene:** ship `.knowledge/.obsidian/graph.json` defaults (colour groups by `tag:#type/…`, hide `decisions` and branch nodes by default via a filter, show orphans off) only if no `.obsidian` config exists; never overwrite the user's. `.knowledge/` stays gitignored; `.obsidian` inside it is local to the user.
8. **Link validity check:** a `utils/check-vault.sh` that fails if any `[[...]]` in `.knowledge/` is unresolved, or any two `.md` files share a basename. Run it at the end of `digest.sh`.

The librarian keeps reading these as plain markdown; wikilinks are readable text, and the
pointers still resolve to filenames. `CLAUDE.md` must tell the agent that `[[x]]` means
`.knowledge/**/x.md` (and that `.knowledge/` is still never cited as a source).

## Layout

```
.knowledge/index.md                                   # unchanged
.knowledge/connections.md                             # edges become [[links]]
.knowledge/<proj>/<proj>.overview.md                  # was overview.md
.knowledge/<repo>/<repo>.md                           # was index.md (baseline)
.knowledge/<repo>/<repo>.decisions.md                 # was decisions.md (baseline)
.knowledge/<repo>/branches/<repo>@<slug>.md           # env: full map; feature: delta vs baseline
.knowledge/<proj>/branches/<proj>@<slug>.md           # cross-repo group (phase 4)
```

Branch file frontmatter: `type: branch`, `branch`, `commit`, `base`, `merge-base`,
`kind: env|feature`, `status: active|merged|stale|deleted`, plus the Obsidian fields above.
`<slug>` = branch name with `/` → `__`.

## Phases

### Phase 0 — Obsidian-ready baseline (before any branch work)
Branch notes multiply nodes, so fix the graph first.
- [x] Rename migration (one script, idempotent): unique filenames per "Obsidian vault" §1. Update `utils/digest.sh`, `utils/backfill.sh`, `mcp/librarian_core.py`, `CLAUDE.md`, and any hard-coded `index.md`/`decisions.md` path; grep for stragglers.
- [x] Prompts in `digest.sh`/`backfill.sh`: emit wikilinks, the frontmatter schema, and the `## Connections` section; replace the `uplink` relative link (`digest.sh:122-124`) with `[[proj.overview]]`.
- [x] `connections.md` prompt: edges as `[[a]] → [[b]]` lines; roster as links. Add a deterministic post-step that derives each repo's `Depends on / Used by` from those edges, so the two never disagree.
- [x] Rewrite `.knowledge/index.md` table cells as wikilinks.
- [x] `utils/check-vault.sh` (unique basenames, no unresolved `[[ ]]`) wired into the end of `digest.sh`.
- [x] Backfill existing files: mechanical rewrite of links and frontmatter (no Claude turns) for maps/overviews/decisions; `connections.md` edge links need one Claude pass (aggregation only, `DIGEST_AGG_ONLY=1`).
- Exit: open `.knowledge/` in Obsidian; graph shows ~110 distinctly named repo nodes clustered by project, with cross-project edges; `check-vault.sh` passes; `ask.sh` answers a known question as before.

### Phase 1 — Read access (cheap, ship first)
- [x] `loop.sh`: replace reliance on pull's side effect with an explicit `git fetch --all --prune` per repo, so deleted branches drop out.
- [x] Resolve and record each repo's default branch (`origin/HEAD`) for use as the baseline.
- [x] Add `Bash(git grep:*)` to the ask/digest allowed tools (`git show`/`git diff` already allowed in `MAP_TOOLS`); check `utils/ask.sh` and `mcp/librarian_core.py` allowlists.
- [x] `mcp/`: add optional `branch` parameter to `ask_librarian` and `search_code` (search via `git grep <pat> origin/<branch>`).
- [x] **Cache key** for ask_librarian answers must include the branch. Verify how it is keyed today.
- [x] `CLAUDE.md`: citation format `repo@branch/path:line`; answers must name the branch; unmerged branch behavior is flagged as such.
- Exit: "what does production do differently from main in echo-broker-and-executor-service?" answers with cited branch refs, with no new .knowledge files.

### Phase 2 — Per-branch maps
- [x] `digest.sh` branch pass, after the per-repo map pass. Candidate set: env branches always; feature branches with a commit in the last N days (default 60), capped per repo (default 10); skip `dependabot/*`, `renovate/*`, and merged branches.
- [x] Incremental: skip when the stamped `commit:` equals the branch's current sha (same logic as `digest.sh:135`).
- [x] Env branch → full map prompt reusing the existing repo-map prompt, pointed at `origin/<branch>` via `git show`. Feature branch → delta prompt: `git diff base...origin/<branch>` and `git log base..origin/<branch>`, summarizing what changed and why.
- [x] Force-push handling: if the stamped sha is not an ancestor of the new tip (`merge-base --is-ancestor`), regenerate the delta in full instead of incrementally.
- [x] Status lifecycle: branch merged into base → `status: merged`, body trimmed to a summary; branch gone from remote → `deleted`, then pruned after a grace period.
- [x] Repo `index.md` gains a `Branches:` line (env + active feature branches) so the librarian knows to look.
- [x] Config in `librarian.conf`: `BRANCH_MAX_AGE_DAYS`, `BRANCH_MAX_PER_REPO`, `BRANCH_ENV_PATTERN` (default `production|staging|development|dev|release*`), `LIBRARIAN_NO_BRANCHES`.
- [x] Branch notes follow the Obsidian rules: `<repo>@<slug>.md` names, `base: "[[repo]]"`, tags, and a `Branches:` line in the repo map as wikilinks so the repo node fans out to its branches in graph view.
- Exit: map files for env branches of the top ~5 repos; incremental re-run is ~zero Claude turns; the repo node in graph view links to its branch notes; `check-vault.sh` passes.

### Phase 3 — Retrieval integration
- [x] `ask_librarian` with `branch`: read `branches/<slug>.md` first, then confirm against `origin/<branch>` source.
- [x] Without `branch`: answer from baseline but mention when an env branch materially differs (use the `Branches:` line).
- [x] Update `.knowledge/index.md` generation to surface branch counts per repo.

### Phase 4 — Cross-repo branch groups (only if usage justifies it)
- [ ] Aggregation pass (parallel to `DIGEST_AGG_ONLY`): group active feature branches by identical name across repos within a project, and by ticket id (`c-NNN`) when present.
- [ ] For each group, write `.knowledge/<project>/branches/<proj>@<slug>.md` (links to each member branch note, so a cross-repo change shows as a small cluster in graph view): the per-repo roles and the shared contract being changed, citing both sides.
- [ ] "Edges affected" section in each feature delta: flag when the diff touches a contract named in the project overview or `connections.md`.
- Decide after Phase 3 whether the ~15 shared names justify the pass.

## Implementation notes (what was built, and where it differs from the plan)

Code: `utils/vault.py` (all deterministic vault logic), `utils/check-vault.sh`, and edits to
`utils/digest.sh`, `utils/backfill.sh`, `loop.sh`, `utils/ask.sh`, `mcp/librarian_{core,mcp,http}.py`,
`CLAUDE.md`, `librarian.conf`, `README.md`.

- **Deterministic structure moved out of prompts.** Frontmatter, the project uplink line, the
  `Branches:` line, the `## Connections` section and `index.md` are written by `vault.py`
  (`normalize`, `sync`), not by Claude. Claude writes prose only. Generated parts sit in
  `<!-- vault:… -->` blocks and are rewritten idempotently (a file is only touched when its
  content changes).
- **Tags.** Graph filters need `type/…` tags, so the schema is `tags: [type/<type>, project/<proj>]`
  (+ `branch/env|feature`, `status/<status>` on branch notes), not `[repo, project/<proj>]`.
- **Short wikilinks** (`[[repo]]`) everywhere; they survive folder moves, and tables can't carry `[[a|b]]` pipes.
- **Connections.** `connections.md` and the overviews' "End-to-end flow" use `[[a]] → [[b]] — mechanism`
  lines; `vault.py` derives every repo's `Depends on / Used by` from those lines. The legacy
  `connections.md` is linkified mechanically at migration and marked `edges: mechanical`; the next
  aggregation run does the one Claude pass and drops the marker.
- **Layout guard.** `vault.py ensure` (called by `digest.sh`/`backfill.sh`) exits 3 on a legacy
  `.knowledge/`, so a still-running sync can't mix layouts. `.knowledge/.vault-version` = 2 marks a migrated vault.
  `librarian_core.py` falls back to the legacy filenames until then.
- **Existing `.obsidian/`** (the live vault already has one) is never touched; `graph.json` defaults are
  written only when `.knowledge/.obsidian` is absent.
- **Case-only name clashes** (`Deployment-Manifest` vs `deployment-manifest`, two real repos) are legal on
  Linux but ambiguous in Obsidian; `check-vault.sh` reports them as warnings, not errors.
- **Reading branches.** `git -C <path> show|grep|log|diff|ls-tree *` is *not* matched by
  `Bash(git show:*)`; verified empirically, and the wildcard forms `Bash(git -C * show *)` etc. work while
  `checkout`/`config` stay denied. Those are now in `ALLOWED_TOOLS` (core) and `ask.sh`. Env-branch map
  builds export the tree with `git archive` into `.knowledge/.branch-tmp/` (outside the mirror; removed after
  each branch) so the map prompt can use plain Read/Grep/Glob.
- **Branch pass gating.** The sync (`digest.sh`) runs the branch pass only once `.knowledge/.branches-enabled`
  exists; `backfill.sh` Stage D does the paced first build and then writes the marker. `DIGEST_BRANCHES_ONLY=1`
  runs a single repo's pass regardless.
- **Feature branches that are an ancestor of the default branch** count as merged; a squash-merged branch is
  not detected and ages out via `BRANCH_MAX_AGE_DAYS` (`status: stale`).
- **Env branch at the same sha as the default** gets a deterministic "identical" note (no Claude turn).
- **Not done:** Phase 4 (cross-repo groups); `read_repo_map` for a branch is a bonus, not in the plan.

## Cutover (live `.knowledge/` is still the legacy layout)

A backfill (`tmux librarian-backfill`) and the sync daemon were running when this was built, so nothing
live was migrated or restarted. To cut over:

1. `bash stop.sh`
2. `cp -r .knowledge /tmp/knowledge.bak` (migration is in place; this is the rollback)
3. `python3 utils/vault.py migrate && bash utils/check-vault.sh`
4. `bash init.sh` — the backfill runs Stage D (branch notes); the first digest redoes the `connections.md` edges
5. Restart the MCP servers so they load the new `librarian_core.py`.

## Risks and open questions

- **Cost.** 79 recent feature branches + 118 env refs is a one-time build of a few hundred small Claude turns; steady state should be small. Run the first build through `backfill.sh` pacing rather than inline in `loop.sh`.
- **Mirror-only coverage.** 32 repos in `.repos.input` are not in the mirror; branch coverage is bounded by what is cloned.
- **Stale env branches.** Some repos' production branch lags main (or leads it). Maps must state the divergence (ahead/behind counts) so answers do not present branch behavior as current main behavior.
- **Question to confirm:** which branches does the team actually ask about? If it is only env branches, Phases 1–2 (env only) may be enough and feature deltas can be deferred.
- **Decided (2026-10-30): retention of `deleted`/`merged` branch notes is 30 days** (`BRANCH_RETENTION_DAYS`). Scope: env + feature branches, Phases 0–2.

- **Graph density.** With ~110 repos plus branch notes, the default graph will be a hairball. The shipped graph filter (hide `type/decisions` and `type/branch`) and colour groups are what keep it useful; confirm after Phase 0.
- **Rename blast radius.** Phase 0 touches four consumers at once. Do it as one commit with a grep-clean check, and keep running `ask.sh` before and after on the same question.
- **Decided (2026-10-30): do the rename.** Unique filenames, not a title-labelling graph plugin, so the vault works in stock Obsidian with no user-side dependency.

## Verification

- Open `.knowledge/` in Obsidian: no two nodes share a name; clicking a repo shows project, connections and branches in backlinks/outgoing links; a tag/type filter isolates branches.

- Pick 3 repos (one single-branch, one with env branches, one with many feature branches); run the branch pass; confirm every citation resolves with `git show origin/<branch>:<path>`.
- Re-run with no changes: expect zero Claude turns.
- Force-push a test branch in a scratch clone: expect full-delta regeneration, not a stale incremental.
- Ask the same question with and without `branch`: expect different, correctly qualified answers, and no cache cross-contamination.
