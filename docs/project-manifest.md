# forge project manifest: `forge.project.toml` (schema 1)

Every forge project carries `forge.project.toml` at its repository root. It is
the project's self-description: identity, V1 roadmap, host tools, local checks, services,
deployments, custom metrics, and custom actions. The forge dashboard reads it
and assumes nothing else about a project.

The pydantic models in the dashboard (`src/forge_dashboard/manifest/`) are the
source of truth for this contract. `schema/forge.project.schema.json` is
generated from them and drift-tested. This document describes schema 1; any
extension must stay backward compatible with every manifest valid under the
text below, because other projects are written against it concurrently.

## General rules

- TOML, UTF-8. Unknown keys are a validation error, so typos fail loudly.
- The manifest must be a regular file: a symlinked `forge.project.toml` is refused and reported as an issue, since its bytes would come from outside the repository.
- Every `id` matches `^[a-z0-9][a-z0-9-]*$` and is unique within its table.
  `project.id` is unique across all projects the dashboard knows.
- Paths are repo-relative with forward slashes. Absolute paths and `..`
  segments are rejected.
- Commands are argv arrays, never shell strings. `argv[0]` is resolved on PATH
  (on Windows with PATHEXT). Commands run with cwd = repo root unless `cwd` is
  given.
- Placeholders allowed in argv and env values: `{project_root}` everywhere;
  `{port}` and `{host}` in `[[services]]`; `{report_path}` in `[[checks]]`
  with `report = "junit"`. Any other `{...}` is a validation error. Literal
  braces are written `{{` and `}}`.
- Every command started by the dashboard receives these env vars:
  `FORGE_PROJECT_ROOT`, `FORGE_PROJECT_ID`, `FORGE_DASHBOARD_URL`.
- Validate a manifest with
  `uv run --project <dashboard repo> forge-dashboard manifest validate <path>`;
  it prints each error as `file:line: key.path: message` and exits 1 on
  failure. Editors that understand JSON Schema for TOML can use
  `schema/forge.project.schema.json` from the dashboard repo.

## Top level

| Key | Type | Required | Meaning |
|---|---|---|---|
| `schema` | integer | yes | Manifest schema version. Must be `1`. |

## `[project]` (required)

| Key | Type | Default | Meaning |
|---|---|---|---|
| `name` | string | required | Display name. |
| `id` | slug | required | Stable identifier. |
| `summary` | string, ≤140 chars | required | One-line description. |
| `kind` | `app` \| `service` \| `library` \| `cli` \| `tool` \| `game` \| `research` | required | What the project is. |
| `languages` | list of strings | required | Lowercase language names, e.g. `python`, `rust`, `typescript`. |
| `tags` | list of strings | `[]` | Free-form tags for filtering. |
| `default_branch` | string | `"main"` | Branch that CI status and standards refer to. |
| `homepage` | URL | none | Public page. |
| `docs` | URL or repo path | none | Documentation entry point. |

## `[v1]` (required)

V1 progress. Exactly one source.

| Key | Type | Meaning |
|---|---|---|
| `source` | `"milestones"` \| `"github-milestone"` | Where progress comes from. |
| `target_date` | date, optional | Planned V1 date. |
| `github_milestone` | string | Required when `source = "github-milestone"`. Progress = closed / (open + closed) issues in that GitHub milestone. |

`github_milestone` is only valid with `source = "github-milestone"`, and
`[[v1.milestones]]` only with `source = "milestones"`.

With `source = "milestones"`, one or more `[[v1.milestones]]`:

| Key | Type | Default | Meaning |
|---|---|---|---|
| `id` | slug | required | |
| `title` | string | required | |
| `description` | string | none | |
| `weight` | integer ≥ 1 | `1` | Relative size. |
| `done` | boolean | `false` | |

Progress = sum of `weight` where `done` / sum of all `weight`. The "next
milestone" is the first not-done entry in file order.

## `[requirements]` (optional)

Declare executables expected on the host's PATH. List external tools such as
`uv` and `bun` here. Tools installed into a project environment by those
executables belong in the project's dependency files.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `required` | list of executable names | `[]` | Host tools needed by the project. |
| `optional` | list of executable names | `[]` | Host tools that are advisory. |
| `gate` | table keyed by gate ID | `{}` | Each gate accepts `required` and `optional` lists. |
| `harness` | table keyed by harness ID | `{}` | Each harness takes a `cli` executable and accepts `required` and `optional` lists. |

Lists default to empty. Executables use bare names without paths, flags, or
arguments. Gate and harness IDs are slugs. A harness with a missing CLI or
required dependency is unavailable. Missing required project or gate
executables fail project health, and unmanaged required executables are
warnings. Optional tools and unavailable harnesses are advisory.

```toml
[requirements]
required = ["git"]
optional = ["gh"]

[requirements.gate.pytest]
required = ["uv"]

[requirements.harness.claude]
cli = "claude"
```

The dashboard's Adopt action writes this table using evidence from the
repository, including an empty table when the repository has no declared
host tools.

## `[[checks]]` (0..n)

Local quality checks the dashboard can run and report.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `id` | slug | required | |
| `label` | string | required | |
| `argv` | argv | required | |
| `cwd` | repo path | `"."` | |
| `env` | table of strings | `{}` | |
| `timeout_s` | integer > 0 | `900` | |
| `stage` | `commit` \| `push` \| `ci` \| `manual` | `"manual"` | Where this check lives in the project's gate chain (informational). |
| `report` | `"exit-code"` \| `"junit"` | `"exit-code"` | With `junit`, argv must contain `{report_path}`; the dashboard parses tests, failures, errors, and skipped from the JUnit XML written there. |

## `[[services]]` (0..n)

Long-running processes the dashboard can launch and supervise locally.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `id` | slug | required | |
| `label` | string | required | |
| `description` | string | none | |
| `argv` | argv | required | May use `{port}`, `{host}`. |
| `cwd` | repo path | `"."` | |
| `env` | table of strings | `{}` | May use `{port}`, `{host}`. |
| `host` | string | `"127.0.0.1"` | Bind address passed as `{host}`. |
| `port` | table, optional | none | Port policy, below. Omit for portless services. |
| `ready` | table | `{ kind = "port" }` when `port` is set, else `{ kind = "none" }` | Readiness signal, below. |
| `open` | string, optional | none | URL path appended to `http://{host}:{port}` by the Open action. |
| `depends_on` | list of service ids | `[]` | Started first; their resolved ports are exported to this service as `FORGE_SERVICE_PORT_<ID>` and `FORGE_SERVICE_URL_<ID>` (id upper-cased, `-` → `_`). |

Port policy, discriminated by `policy`:

- `{ policy = "dynamic", preferred = 8740 }`: the dashboard picks a free port,
  trying `preferred` first, and substitutes it as `{port}`. `preferred` is
  optional.
- `{ policy = "pinned", port = 5173, evidence = "..." }`: fixed port.
  `evidence` is required and names where something outside the project
  hardcodes it (OAuth callback, external client config). Convention is not
  evidence.

Every service also receives `FORGE_SERVICE_PORT` and `FORGE_SERVICE_HOST`.

A portless service (no `port` table) cannot use `{port}`, `open`, or the
`port` and `http` readiness kinds, since there is no port to substitute,
probe, or open. `open` and readiness `path` values are URL paths, not full
URLs.

Readiness, discriminated by `kind`:

- `{ kind = "port" }`: every declared port is listening under a process in
  the service's tree.
- `{ kind = "http", path = "/api/health", expect_status = 200 }`:
  `expect_status` defaults to 200.
- `{ kind = "log", pattern = "regex" }`: a stdout/stderr line matches.
- `{ kind = "none" }`: ready as soon as it starts.

## `[[deployments]]` (0..n)

Endpoints that run elsewhere and are monitored, not launched.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `id` | slug | required | |
| `label` | string | required | |
| `url` | URL | required | |
| `machine` | string | none | Host name or label of the machine it runs on. |
| `environment` | `production` \| `staging` \| `preview` \| `dev` | `"production"` | |
| `health` | table | none | `{ path = "/health", expect_status = 200, follow_redirects = false }`, polled over HTTP(S). `path` is required in the table; `expect_status` defaults to 200; `follow_redirects` defaults to `false` so 3xx redirects (for example, to an SSO login page) are not counted as healthy unless explicitly opted in. |

## `[[metrics]]` (0..n)

Project-defined values shown on the dashboard with history.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `id` | slug | required | |
| `label` | string | required | |
| `description` | string | none | |
| `unit` | string | none | Display unit, e.g. `"files"`. |
| `display` | `number` \| `percent` \| `duration` \| `bytes` \| `text` \| `status` | `"number"` | How the value renders. `percent` expects 0–100; `duration` expects seconds. |
| `interval_s` | integer ≥ 30 | `900` | Refresh period. |
| `pinned` | boolean | `false` | Shown on the overview card. |
| `thresholds` | table, optional | none | Any of `warn_below`, `warn_above`, `fail_below`, `fail_above` (numbers). Applied when the reading carries no `status`. |
| `source` | table | required | Below. |

Sources, discriminated by `kind`:

- `{ kind = "command", argv = [...], cwd = ".", timeout_s = 60 }`: stdout
  must be exactly one JSON document matching `MetricReading`. Non-zero exit
  means the reading failed; stderr is shown.
- `{ kind = "http", service = "<service id>", path = "/api/metrics/x" }`:
  GET against the running service; the body is a `MetricReading`. Reported as
  unavailable while the service is stopped. The service must declare a port.
- `{ kind = "file", path = "reports/metric.json" }`: the file holds a
  `MetricReading`.

`MetricReading`:

```json
{ "value": 1234, "status": "ok", "detail": "optional human text" }
```

`value` is a number, string, or boolean. `status` is optional, one of `ok`,
`warn`, `fail`. `detail` is optional.

## `[[actions]]` (0..n)

Project-defined operations, rendered as buttons with self-built forms.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `id` | slug | required | |
| `label` | string | required | |
| `description` | string | none | |
| `argv` | argv | required | |
| `cwd` | repo path | `"."` | |
| `env` | table of strings | `{}` | |
| `timeout_s` | integer > 0 | `3600` | |
| `params` | JSON Schema object, optional | none | `type = "object"` schema for the action's input, written as TOML. The dashboard builds the form from it, validates input against it, and writes the params as one JSON document to the command's stdin. Without `params`, stdin is empty. |
| `confirm` | boolean | `false` | Ask before running. |
| `danger` | boolean | `false` | Destructive styling and typed confirmation. |
| `requires_service` | service id, optional | none | Must be running; its URL is exported as `FORGE_SERVICE_URL_<ID>`. |

Stdout and stderr stream into the job log. The exit code decides success.
Optionally, the action writes an `ActionResult` JSON document to the path in
env `FORGE_ACTION_RESULT`:

```json
{ "summary": "Re-indexed 1,204 files", "links": [{ "label": "Report", "url": "http://..." }], "artifacts": ["reports/index.json"] }
```

Every `ActionResult` key is optional.

## `[launch]` (optional)

| Key | Type | Meaning |
|---|---|---|
| `instructions` | string | Markdown, or a repo-relative path to a `.md` file inside the repo. Shown as the project's launch and interface instructions. When unset, the dashboard shows the README's first setup or run section instead. |
| `primary_service` | service id | The service the Launch button starts (with its dependencies) and opens. When unset, the first declared service. |

## `[forge]` (optional, written by tools)

| Key | Type | Meaning |
|---|---|---|
| `template_revision` | string | forge commit the repo's standards were last aligned to. |
| `aligned_at` | datetime | When that alignment happened. |

## Cross-table rules

Beyond the per-key rules above, a manifest is rejected when:

- two entries in one table share an `id`;
- `depends_on`, a metric's `source.service`, `requires_service`, or
  `launch.primary_service` names a service that is not declared;
- `depends_on` lists the service itself or forms a cycle.

## What the manifest does not hold

User-managed state lives in the dashboard, keyed by `project.id`: status
marker, notes, favorites, schedules, fork-sync policy. Git, fork, CI, and
issue information is derived from the repository and GitHub, never declared.

## Gate hook-id conventions

Standards checks identify gates by `.pre-commit-config.yaml` hook id. Beyond
forge's base hooks, use these ids per language so gates stay identifiable
across projects:

| Language | Commit-stage hook ids |
|---|---|
| python | `ruff-format`, `ruff-check`, `mypy` |
| rust | `cargo-fmt`, `cargo-clippy` |
| typescript | `biome`, `tsc` |

The push stage keeps the single hook id `tests-and-diff-coverage`, covering
every language's tests and the ≥90% changed-line coverage threshold.

## Example

```toml
schema = 1

[project]
name = "Reelcut"
id = "reelcut"
summary = "Turns raw recordings into short edited reels"
kind = "app"
languages = ["python", "rust", "typescript"]
tags = ["video", "ml"]

[v1]
source = "milestones"

[[v1.milestones]]
id = "library"
title = "Library scan, probe, proxies"
weight = 2
done = true

[[checks]]
id = "tests"
label = "Python tests"
argv = ["uv", "run", "pytest", "-q", "--junitxml", "{report_path}"]
report = "junit"
stage = "push"

[[services]]
id = "app"
label = "Reelcut"
argv = ["uv", "run", "reelcut", "serve", "--host", "{host}", "--port", "{port}"]
port = { policy = "dynamic", preferred = 8740 }
ready = { kind = "http", path = "/api/health" }
open = "/"

[[metrics]]
id = "indexed-media"
label = "Indexed media"
unit = "files"
pinned = true
source = { kind = "command", argv = ["uv", "run", "reelcut", "metrics", "indexed-media"] }

[[actions]]
id = "reindex"
label = "Re-index library"
argv = ["uv", "run", "reelcut", "index", "--params-stdin"]

[actions.params]
type = "object"
properties.full = { type = "boolean", default = false, title = "Full rebuild" }

[launch]
instructions = "docs/LAUNCH.md"
primary_service = "app"
```
