# forge dashboard

A local control room for every project created with
[forge](../Tests/forge). One glance answers which projects are healthy, what
moved recently, what is running and where, what is failing, how close each
project is to V1, and what needs you. One click runs the routine work: gates,
launches, fork syncs, bringing a repo up to forge's standards, triaging
issues, and delegating work to an agent.

## Run it

```powershell
./run.ps1          # Windows PowerShell
run.cmd            # Windows cmd
./run.sh           # macOS / Linux
```

Install uv and Bun with your package manager before launching. On Arch with
arcus, add the `uv` and `bun` packages to your arcus module. If you don't
have a package manager, pass `--install-tools` as the first argument to the
launcher to download any missing tools from their upstream installers.

The TUI runner installs project dependencies, builds the WebUI (skipped when
nothing changed), starts the API on a free port (preferring 8760), and opens
the browser once it answers. Without a terminal it streams prefixed logs
instead of drawing the TUI.

| Runner flag | Effect |
|---|---|
| `--dev` | also run the Bun dev server with hot reload, proxied to the API |
| `--check` | report host-tool requirements through Forge doctor and check ports, then exit |
| `--no-browser` | do not open the WebUI |
| `--no-autostart` | open the TUI without starting services |
| `--only NAME ...` | manage a subset of services |
| `--plain` | stream plain logs even on a terminal |

Runner preflight and project health use the same Forge doctor report. Put a
doctor-enabled `forge` CLI on PATH, or set `FORGE_DASHBOARD_FORGE_REPO` to
a trusted Forge checkout containing `forge doctor`. The dashboard runs the
doctor from that checkout using its current Python. It installs no Forge
dependencies for the check.

Preflight checks the dashboard's own manifest. For other projects, dashboard
health reports missing required tools and warns about unmanaged required
tools. Project health checks do not execute the project's tools to obtain
versions. The launcher's `--check` uses an already initialized dashboard
environment and installs no tools. Project health refreshes every five
minutes and when you refresh a project.

The interactive API binds only to loopback and checks the request's `Host`
and browser `Origin`. For remote fleet inventory, configure the separate,
read-only `[snapshot]` listener with bearer authentication.

In the TUI: `s` start, `x` stop, `r` restart, `o` open the WebUI, `l` write
the log to `logs/`, `a`/`z` start or stop all, `?` every key, `q` quit (stops
everything it started).

On first launch the dashboard scans your home folder (skipping hidden
folders, caches, `node_modules`, virtualenvs, and `AppData`) for projects:
folders with a `forge.project.toml`, forge itself (the standards source), and
repos whose `AGENTS.md` and gate config derive from forge's but have no
manifest yet. Add any other folder by hand, and change the scanned folders,
in Settings. State lives in the per-user data dir; set
`FORGE_DASHBOARD_DATA_DIR` to use another. Host-local reserved ports (skipped by
dynamic port allocation in both the runner and project services) default to
`8000` and `8317`; override them per host in `<data_dir>/host.toml`
(`reserved_ports = [...]`, or `[]` for none) or with
`FORGE_DASHBOARD_RESERVED_PORTS` (comma-separated ports, or empty to clear; the
environment variable takes precedence over `host.toml`).
Pinned services always check live port holders independently.

## What it does

- **Overview.** A card or a table row per project: the lifecycle status you
  set, computed health with its reasons, time since the last commit or edit,
  V1 progress with the next milestone and days left, local checks, CI,
  issues and pull requests, git state, fork drift, standards compliance,
  running services with their real addresses, deployments, pinned custom
  metrics with sparklines, and whether an agent is working in it now. Search,
  facet filters, sort, grouping, saved views, favourites on top, keyboard
  travel (`j`/`k`, `Enter`, `f`, `/`), density, and light and dark themes.
  Every view is a URL.
- **Departures board.** Project, failing, running-service, and
  needs-attention counts, the next scheduled jobs, and the jobs running now.
- **Project page.** Launch instructions with a Launch button and the
  supervised services' live logs; quality (checks with history charts and
  JUnit failures, pre-commit gates, coverage, GitHub Actions runs with
  re-run); issues and pull requests with comment, label, close, and delegate
  to an agent; git with diffs, branches, commits, worktrees, stashes, tags,
  and releases; fork sync; standards; metrics; custom actions; agent sessions
  and transcripts; an activity timeline; notes; per-project settings.
- **Forks.** Upstream detection, a conflict prediction before syncing, and
  syncs that always run in an isolated worktree: merge or rebase, the agent
  (`claude -p`) resolves conflicts, the checks run, and nothing lands or
  pushes unless the fork's policy says so. Manual or scheduled, per fork.
- **Standards.** Compliance against forge's live templates with per-check
  detail, and Bring up to standards (or Adopt, for a repo without a
  manifest) on a branch you review and merge.
- **Jobs, services, and the machine.** Every long action is a job with a live
  ANSI log. Services across projects, CPU, memory, GPUs, disks, and the port
  map with conflicts.
- **Forge runs, activity, notifications.** forge's evaluation runs step by
  step with their output, one timeline of everything, and desktop
  notifications for CI failures, fork conflicts, crashes, and check
  regressions.
- **Command palette.** `Ctrl+K` jumps to any project or page and runs any
  action.

Beyond the brief: the departures board, saved views, Claude Code session
insight per project, delegating an issue to an agent on a branch, dependency
updates by agent, build-artifact cleanup, backup and restore, report export
(`/api/report.md`), a scripting API (`/api/projects`), and a CLI
(`uv run forge-dashboard list | status | check | sync`).

## Move deferred work into issues

Run `uv run forge-dashboard deferred scan /path/to/repo` for counts from the
repository's committed HEAD. Add `--details` and redirect stdout to a
private inventory JSON file to review each tracked TODO file or TODO/FIXME
comment. A tracking file is one entry. The detailed inventory includes
source text, so keep it local. It lists files with unsupported comment
syntax for manual review.

```sh
uv run forge-dashboard deferred scan /path/to/repo --details > /private/work/inventory.json
```

For each approved entry, prepare a JSON report with the issue's `title` and
`body`. Review the report and repository, then select the entry by its
one-based position in the inventory. Use a private directory for the report
and patch as well.

```sh
uv run forge-dashboard deferred apply /path/to/repo --repo owner/repo \
  --inventory /private/work/inventory.json --entry 1 --report /private/work/report.json \
  --approve > /private/work/source.patch
```

After the command succeeds, check and apply the patch from your chosen branch.
The patch replaces a comment in place or replaces a tracking file with a
sibling link ending in `.issue.md`.

```sh
git -C /path/to/repo apply --check /private/work/source.patch
git -C /path/to/repo apply /private/work/source.patch
```

An issue can already exist if verification fails. Retry with the same
approved report and dashboard data directory to recover the existing issue.
When identical entries cannot be distinguished, use the original inventory
or apply the earlier verified patch before filing another issue. Other
edits near an unlinked issue can also require reconciling that issue first.
Scan again when changes to the surrounding source invalidate a saved approval.

## Make a project dashboard-aware

Add a `forge.project.toml` at the repo root. It declares V1 milestones,
checks, services, deployments, custom metrics, custom actions, and launch
instructions; beyond `[project]` and `[v1]` everything is optional.
[`docs/project-manifest.md`](docs/project-manifest.md) is the contract and
[`schema/forge.project.schema.json`](schema/forge.project.schema.json) its
JSON Schema. Validate one with:

```sh
uv run forge-dashboard manifest validate path/to/repo
```

This repo's own [`forge.project.toml`](forge.project.toml) is a working
example: a dev service, two pinned metrics, and three custom actions.

## Develop

```sh
uv sync --group dev
bun install --cwd web
uv run --locked pre-commit install --install-hooks -t pre-commit -t pre-push
```

| Task | Command |
|---|---|
| Python tests | `uv run pytest -q` |
| Frontend tests | `bun test` (in `web/`) |
| Commit-stage gates | `uv run --locked pre-commit run --hook-stage pre-commit --all-files` |
| Push-stage gates | `uv run --locked pre-commit run --hook-stage pre-push --all-files` (requires Gitleaks, OSV-Scanner, and Semgrep on PATH) |
| Coverage gate | `uv run --locked pre-commit run tests-and-diff-coverage --hook-stage pre-push --all-files` (requires a clean tree and `origin/main`; set `DIFF_COVER_COMPARE_BRANCH` for another base) |
| Regenerate API types and fixtures | `bun run gen:api` (in `web/`) |
| Live agent tests (spend tokens) | `FORGE_DASHBOARD_LIVE_AGENT=1 uv run pytest -m live` |

[`AGENTS.md`](AGENTS.md) links the pinned forge working rules,
[`docs/SPEC.md`](docs/SPEC.md) the specification, and
[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) every decision the spec left
open.

## License

MIT. See [LICENSE](LICENSE).
