# Architecture and decisions

The spec (`docs/SPEC.md`) says what to build. This file records how, and every
decision the spec left open, with the reason. Newest decisions are appended
to their section.

## Repository and gates

- **Pinned forge standards.** The dashboard consumes forge's published hooks,
  reusable `gates.yml` workflow, and linked AGENTS.md working rules at the
  commit recorded in `forge.project.toml`. Local hooks run Python and
  TypeScript format, lint, and type checks. Forge's push-stage coverage hook
  takes `--python --bun --bun-dir web` and enforces 90% changed-line coverage
  across both languages. CI runs both hook stages on Linux, macOS, and Windows
  and merges their coverage reports.
- **Frontend hooks run whole-project.** `biome` and `tsc` use
  `pass_filenames: false` and run from `web/` through `bun run --cwd web`, so
  the hook entry needs no PATH tricks for `node_modules/.bin` on Windows.
- **No `pytest-textual-snapshot`.** Its pinned syrupy requires pytest < 9,
  and forge pins pytest >= 9.1. TUI snapshots are plain-text renders of the
  compositor, compared to committed files.

## Manifest contract

- **Two validation layers, one error format.** Field-level rules live on
  pydantic fields; cross-field rules (placeholders allowed by sibling
  settings, unique ids, references, cycles) live in model validators that
  raise `ManifestRuleViolation` carrying locations relative to the model.
  pydantic keeps the exception in the error context, so the loader joins the
  outer and inner locations and every rule points at an exact key.
- **Line numbers.** `tomllib` has no positions, so `manifest/locator.py` scans
  documents `tomllib` already accepted and records the line of every header,
  key, and array element under the same concrete path pydantic reports.
  Discriminated-union tags in error locations are dropped by matching them
  against the discriminator values present in the document.
- **Placeholders use `string.Formatter`.** The contract's `{name}` with
  `{{`/`}}` escapes is exactly `str.format` syntax, so parsing and rendering
  reuse the standard library. Conversions and format specs are rejected.
- **Clarifications added to the contract (backward compatible).** A portless
  service cannot use `{port}`, `open`, or port/http readiness; `open` and
  readiness paths are URL paths; a metric's HTTP source service must declare a
  port; `github_milestone` and `[[v1.milestones]]` are exclusive by source;
  `ActionResult` keys are all optional; a "Cross-table rules" section lists
  the reference and uniqueness checks. None of these accept less than a
  manifest that could ever have worked.
- **`schema` field alias.** The top-level key `schema` would shadow a pydantic
  `BaseModel` attribute, so the model field is `schema_version` with alias
  `schema`; the generated JSON Schema uses the alias.

## Processes and supervision

- **`mypy_path = "src"`** is added to forge's mypy settings. With
  `explicit_package_bases` and a `src/` layout, mypy otherwise names modules
  `src.forge_dashboard...` and, under `ignore_missing_imports`, silently
  types every cross-module import as `Any`. This tightens the gate.
- **Every subprocess goes through `process/tree.py`.** Windows children start
  suspended in a new process group, join a kill-on-close Job Object, then
  resume; job membership (not the parent chain) defines the tree, so orphaned
  grandchildren of `uv run`/`bun run` are found and killed. POSIX children
  start a new session and the group is signalled. `spawn` is
  cancellation-safe: a cancel during creation still kills the child.
- **Launch plans layer env over ours.** `LaunchPlan.env` and `PreStep.env`
  are overrides; the supervisor merges them with its own environment, since a
  Windows child without `SYSTEMROOT` cannot even open a socket.
- **Agent harnesses, job commands, and worktree commits inherit a minimal environment.**
  The allowlist covers executable lookup, user and tool directories, temporary
  files, and locale. Jobs can supply explicit settings such as manifest check
  variables. Git network jobs can also use the user's SSH agent. Agent harness
  authentication uses the harness's own configuration. This limits inherited
  environment variables only. Delegation briefs quote GitHub issue text as
  untrusted input.
- **Issue delegation requires Bubblewrap and Linux user namespaces.** Each
  repository command runs offline in a separate namespace with a private home
  and temporary directory. The delegated worktree is the only writable host
  mount. The sandbox hides the linked Git directory, host home and host sockets.
  The built-in agent sends model requests through the dashboard to the Anthropic
  Messages API using `FORGE_DELEGATE_ANTHROPIC_API_KEY`. Repository subprocesses
  never receive that key. A custom harness runs entirely inside the offline
  sandbox with the same filesystem limits. Git disables hooks, content
  filters, and diff and merge drivers for the delegated checkout, commit,
  branch review, landing and push.
- **A start is active immediately.** `Supervisor.start` moves the service to
  `starting` before its task first runs, so a dependent waiting for readiness
  never mistakes a just-started provider for a stopped one.
- **Host-local reserved ports live in one config.** `core/host_config.py` loads
  `reserved_ports` from `<data_dir>/host.toml` with
  `FORGE_DASHBOARD_RESERVED_PORTS` taking precedence over the file and
  `(8000, 8317)` as the default when neither overrides it. Keeping this outside
  SQLite lets both the runner (before any database opens) and
  `ProjectServicesService` share one source of truth, and keeps state-backup
  restores from overwriting another machine's port reservations. Only dynamic
  port allocation filters against the reserved set; pinned services still check
  live port holders directly.

## Services framework

- **Services are constructed before the event loop starts; storage opens in
  the lifespan.** Constructors do no I/O, so the app (and its OpenAPI
  document) can be built without a database, which is how
  `forge-dashboard openapi` exports the schema the TypeScript types are
  generated from.
- **Every action is a typed route.** Each `@action` becomes
  `POST /api/services/{id}/actions/{action}` with its own request and
  response models (a generated endpoint gets a real `inspect.Signature`), so
  OpenAPI carries every model. WebSocket-only models are merged into the
  OpenAPI components for the same reason.
- **Query actions.** The descriptor adds `query: bool` to the spec's action
  fields: read-only requests (job logs, diffs, issue lists) are actions too,
  so they share validation and typing, but the generic UI never renders them
  as buttons.
- **State patches are RFC 6902.** The state hub coalesces changes for 50 ms,
  diffs with `jsonpatch`, and numbers revisions per service; a client that
  falls behind gets a fresh hello with snapshots instead of a gap.
- **The WebSocket handler uses an anyio task group.** Raw asyncio tasks inside
  a connection made the ASGI server's anyio cancel scope leak a
  `CancelledError` on roughly one close in seven (reproduced in a loop,
  fixed, then 40 clean runs).
- **Jobs own concurrency.** A job names resources (`agent`, `checks`,
  `repo:<project>`) and is queued until it holds all of them, acquired in
  sorted order so two jobs can never deadlock. "One agent run at a time" and
  "never two checks in one repo" are both this mechanism. `ATTENTION` is a
  terminal job status for work that finished but parked for the user.
- **x-ui extensions** beyond the spec vocabulary: `bind` (fill from page
  context, e.g. the current project), `tones` (per-enum tone for badges and
  boolean flags, always paired with text), `min`/`max`/`step` (sliders),
  `short_label` (dense headers; `""` leaves a value unlabelled), `slot`
  (overview card placement), `hide_zero` (leave zero counts out of dense
  views), and the `markdown` and `chip` display formats (a chip is a marker someone
  set, such as a lifecycle status, shown neutral unless it asks for help). `columns` also applies to an
  object-valued field: it picks the sub-fields a dense view shows.
- **Two composite object formats.** `format: "progress"` reads `done`,
  `total`, `caption`, and an optional `detail` line; `format: "badge"` on an
  object reads `level` and lists the remaining fields on hover. A dense
  boolean reads as a flag: its label when true, nothing when false.
- **Output-only OpenAPI schemas require every field.** pydantic serializes
  every field, but its serialization-mode schema leaves defaulted ones
  optional, so generated TypeScript guarded values that are always present.
  `require_output_fields` marks every property required on schemas reachable
  only from responses and the stream; schemas shared with request bodies keep
  their optional fields.
- **Generated artifacts are pinned by tests.** `web/openapi.json` and the
  descriptor fixture `web/test/fixtures/services.json` are written by
  `bun run gen:api` (LF endings) and compared to the live app in pytest, so a
  backend change that forgets to regenerate fails the suite.
- **The events service registers first.** It subscribes to the bus in
  `start()`, so registering it first means no later service can publish
  before the subscription exists, and it stops last. A notification's kind is
  derived from the declared event classes' `notify_kind` rather than stored.
- **Restore is phased.** Stop every service, restore the database, reload
  every config, start every service, after writing a safety backup; this
  keeps `Runtime`'s rule that all configs load before any `start()`.
- **Build output is offered for cleanup only when git ignores everything in
  it.** "Git tracks nothing inside" still offered an untracked `build/` holding
  new source; now every file must be ignored, nested repositories are skipped,
  and a project without git offers nothing unless the request opts in.
- **Services restart.** `start()` after `stop()` is part of the `Service`
  contract, because restore stops and starts every service; services that
  register hooks do it once in `__init__`, and loops run under
  `core.tasks.repeat`, which logs a failing round and keeps going.
- **Scheduled catch-up waits for projects.** A schedule that came due while
  the dashboard was off runs once the project registry has loaded
  (`targets_ready`), not before, when its project does not exist yet.
- **The database serializes writes.** A write is its statement plus its
  commit under one lock, and snapshots (`VACUUM INTO`) and restores take the
  same lock: a snapshot landing between another task's statement and commit
  deadlocked the shared connection.
- **Per-project overrides live in dashboard state.** Check schedules, fork
  policies, editor commands, hidden flags, and metric interval overrides are
  kv entries keyed by project id; the manifest stays the default and is never
  written by these settings.
- **Automation policy belongs to the maintainer.** Settings → Automation
  stores policies in the dashboard database under case-insensitive GitHub
  `owner/name` identities. Each entry names the maintainer's GitHub login
  and the provider for automated calls. Automation defaults to off. When
  enabled, only selected actions are eligible to run without approval.
  `AutomationService.policy_for_project` reads the current origin for issue
  and scheduling work. The manifest has no automation policy fields.
- **Remote writes go through the write broker.** Explicit dashboard actions
  supply approval. Automatic fork pushes require both the fork's auto-push
  setting and permission to push to every effective push URL. GitHub actions
  use the repository named by the live origin. The broker journals
  `started` before dispatch and `done` or `failed` afterward in the
  `remote_write_audit` SQLite table. Entries store intent hashes, destinations,
  refs or resource identifiers, and failure types. Credentials and request
  bodies stay out of the audit.
- **Retries check the remote.** Push recovery checks the exact commit and
  branch against the push URL. GitHub issue, comment, and pull request
  creation carries a hidden intent marker so recovery can find the created
  resource even if the dashboard stopped before saving its receipt. Clients
  can supply an `Idempotency-Key` action header and reuse it across retries.
  The journal rejects reuse of a key with a changed destination or payload.
  The action dialog reuses the key while retrying an unchanged form and
  creates a fresh key for a new submission.
- **Automated model calls reserve quota at dispatch.** Scheduled actions
  carry their origin into the job, and background jobs can pass
  `automated=True` to `JobsService.submit`. The agent harness checks the
  repository's route, reserves against the account in the local
  `~/.agents/usage/budget.py --refresh` feed, and launches that provider's
  native CLI with its default local login. Each reported window, including
  model-scoped limits, must have current data and room below the even
  pace line. The line reaches the configured ceiling minus the interactive
  reserve at reset. The quota allocation sliders in Automation settings
  divide that budget among enabled repositories on each account. A zero
  weight disables automated model calls for that repository. Admission
  favors the repository whose next call would use the smallest fraction
  of its allocation in its most constrained window. A queued call can
  borrow idle allocation after preserving the remaining shares of other
  repositories with approved issues, automated jobs waiting on resources,
  or model calls in the admission queue. The ceiling and pace line still
  apply to every call.
- **Reservations survive restart.** The quota ledger stores the before
  observation and reservation in SQLite before launch. The first
  accepted post-call observation settles an ended or interrupted call.
  On POSIX the launched process inherits a file lock, so recovery can
  recognize a still-running harness after a dashboard crash.
  Each observed increase is attributed once. When several calls settle
  together, the ledger divides the increase by their reservation sizes.
  The largest attributed increase for a call type is its future estimate,
  bounded below by the configured minimum. Interactive usage can also
  contribute to the observed increase. The ledger charges at least the
  reservation when a feed rounds or delays usage.
- **Issue approval belongs to a local generation.** The ledger uses the
  canonical GitHub repository and issue number. GitHub edit IDs and timeline
  events record changes even when an issue returns to its earlier text or
  labels. Opening an issue in the dashboard records the generation shown at
  delegation confirmation. Manual approval and verified vouches share one
  dispatch slot. The `queue-issue` policy also queues maintainers' own issues
  for delegation, excluding issues created through the dashboard write
  broker. Maintainers can dispatch a specific issue in the Issues tab.
  The **Delegate next queued issue** action and the opt-in **Start queued
  issue fixes** policy use the same quota scheduler. It takes the highest
  severity and smallest effort issue in each eligible repository, with
  issue number as the tiebreaker, then picks the repository with the largest
  deficit against its quota allocation. Unassessed issues receive medium
  severity and effort. The scheduled path honors the Scheduler pause.
  Queued fixes use a Claude subscription on Linux. Each model turn runs
  in a tool-free sandbox and takes a separate quota reservation. The
  dashboard executes returned commands in the offline worktree sandbox
  and keeps the resulting branch for review.
  The `issue_check_retries` repository setting limits extra implementation
  attempts on the same worktree after check failures. The branch can land
  only after checks pass and the generation is still current. A local
  fast-forward or a merged PR for the checked commit marks the issue done.
  The ledger never writes issue labels to GitHub.
- **Batch landing is a separate repository opt-in.** It requires **Land
  checked issue branches** and **Merge branch** in Automation settings.
  The queue uses repository polling and honors the Scheduler pause. It
  requires current owner authorization, passing gates from a committed
  snapshot, and a positive independent review of the exact local target
  and source commits. A checked-out target waits for a manual merge. An
  advanced target needs fresh review evidence before the next compatible
  branch can land. The broker records the intent before the ref update and
  confirms the receipt using the target ref and its reflog before cleanup.
  Ambiguous attempts keep their worktrees for inspection. The confirmed
  receipt is available by branch run ID after cleanup. Automatic cleanup
  removes an unchanged, clean worktree and retains its source branch.
- **Landed issue reviews have their own opt-in.** Repository polling
  requests a quota-backed, tool-free Claude review of the exact commits in
  a confirmed landing receipt when **Review landed issue changes** is enabled,
  including landings confirmed before the opt-in. A quota denial
  defers the review without counting an attempt; a review or publication that
  fails three times for one landing stops. The review stores only an explicitly public follow-up in its durable job
  result. Publication also requires **Create issue**. The issue broker
  journals the landing receipt identity, commits, original parent generation,
  and resolved lineage before dispatch, so polling can recover an accepted
  issue even after permissions change. Private scanner findings continue to
  require manual approval in Quality.
- **Agent reports enter the same issue ledger.** When the repository enables
  automatic `create-issue`, issue implementation and dependency-update runs
  can end their successful harness response with a single `forge-issue`
  JSON block containing a title and body. The dashboard supplies the
  destination, run ID, commit SHA, and parent issue, then authorizes and
  journals the write through the broker. Reports reuse an open issue with
  the same case-insensitive, whitespace-normalized title. The audit records
  both matches and creations, so replay resolves to the same issue even
  after it closes. Polling recovers interrupted creates by checking the
  marker, payload and GitHub creator ID. Plausible matches with edited
  provenance stay untrusted and cannot spawn follow-up reports while the
  write is unresolved. At most three follow-up generations can descend
  from an issue. Created issues enter the lifecycle as `untrusted`,
  including when the GitHub credential belongs to the maintainer.
- **Security report import is local and manual.** Quality shows the inbox
  for each GitHub origin under the dashboard data directory. Supply one
  UTF-8 JSON bundle with `repo` (the GitHub owner/name), `sha` (the full
  source commit), and `gitleaks`, `osv`, and `semgrep` (the three tools'
  parsed JSON outputs). Use Gitleaks with full redaction, OSV-Scanner in
  offline mode against local advisory data, and Semgrep with Forge's pinned
  local rules. Supply the bundle from a trusted local scan and restrict its
  file permissions. The importer checks the claimed origin and source
  commit and keeps the original bundle in the inbox.
  Findings group secret and static analysis matches by scanner rule and
  file, and dependency matches by ecosystem, pinned package version and
  advisory group. Only opaque identities, safe categories, and repository
  provenance enter storage. Review the generated issue summary and its
  destination in Quality before approving a brokered write. Scheduled and
  agent-branch scanning are tracked in
  [issue #4](https://github.com/poipoi300/forge-dashboard/issues/4).
- **Vouched pickup fails closed against post-vouch tampering.**
  `fetch_vouch_subject` reads issue/PR content, labels, timeline events
  (including PR commits and head/base mutations), GraphQL `userContentEdits`
  (requiring explicit pagination flags and node lists), comment edit histories,
  and PR reviews in one atomic GraphQL query with `followRenames: false` and
  canonical `nameWithOwner` verification against the live git origin.
  `domain/vouch.py` verifies the item is open, the active vouch label came from
  the maintainer or a configured `trusted_vouchers` login (or immutable
  `trusted_voucher_ids`), no untrusted edit or title rename landed at or after
  vouching, comment edits belong solely to trusted vouchers, and PR heads have
  no post-vouch commits/force-pushes/base changes and carry a strictly
  pre-vouch (`< vouched_at`) trusted `APPROVED` review or unedited-after-vouch
  `vouch-sha:` attestation for the exact head SHA. `VouchedPickupService`
  reserves dispatch keys independently of skip history before queueing
  (releasing only confirmed transient preflight failures before worktree
  creation, including GraphQL 200 rate limits and HTTP 502/503/504, and cleaning
  up any partially created worktree/ref first), classifies missing subjects vs
  missing repositories via typed `NotFoundError.resource`, enforces
  `policy.provider_route`, acquires the agent slot before revalidating live
  policy, bound harness config, and issue state (re-checking full vouch
  authorization synchronously after GitHub awaits, before worktree creation,
  and immediately before harness spawn), runs inside Bubblewrap isolation with
  `gitops.without_project_code` (including credential-helper lockdown), and
  lands strictly on local worktree review branches. Background pickup can
  run a custom offline harness or use the sandboxed Claude subscription
  with quota admission. Explicit **Scan vouched issues** can use the
  separately billed built-in API model.
- **Harness adapters normalize to one transcript shape and fail closed on
  tool restrictions.** `domain/harness.py` has built-in adapters for `claude`,
  `codex`, `grok` and `opencode`, plus `custom` static-executable argv
  templates. A custom template receives the prompt over stdin or
  `{prompt_path}`, never as `{prompt}` in argv; a saved legacy `{prompt}`
  template disables only the harness and keeps the other settings.
  - Each adapter runs under `tree.minimal_env()` plus non-secret provider
    config paths and URLs. API keys and URLs with credentials stay out of the
    child's environment, and CLIs authenticate through their own stores.
  - An adapter enforces a run kind's `allowed_tools`, `disallowed_tools` and
    `permission_mode`, or refuses the run before launch. Claude gets
    `--tools`, `--setting-sources ""`, `--strict-mcp-config` and
    `--permission-prompts none`. OpenCode gets `--pure`,
    `OPENCODE_DISABLE_PROJECT_CONFIG=1` and a per-run agent that denies every
    built-in tool it doesn't allow. Codex and Grok refuse exclusive
    `allowed_tools` lists.
  - `TranscriptNormalizer` turns each provider's JSONL into Claude-style
    stream-json records, reading output in chunks so lines over 64 KiB never
    fail. It redacts credential keys, runtime secret values and
    `name=value` credentials before anything reaches transcripts, job logs or
    live events. Redaction keeps JSON text valid, so agent issue reports still
    parse.
  - T3 Code execution waits on a CLI that can bind an existing worktree,
    enforce tool policies and cancel runs (#42). T3 session and process
    insight is read-only.
- **Session insight reads every installed provider without touching source
  files.** `domain/agent_sessions.py` scans Claude, Codex, Grok, OpenCode
  (`opencode.db`), and T3 Code (`statev2.sqlite`) stores alongside live agent
  processes (publishing allowlisted metadata without raw argv). File-backed
  transcripts and cwd headers cache by `(size, mtime_ns)`, and SQLite WAL
  databases open zero-copy read-only (`immutable=1` when idle, `mode=ro` when
  `-wal`+`-shm` already exist, bounding orphan-WAL snapshot copies to 64 MiB and
  caching only successful reads) so source directories stay untouched.

## Projects, launch, and logs

- **Launch instructions.** `projects.launch-guide` returns
  `[launch].instructions` (inline markdown, or a repo-relative `.md` path
  that must resolve inside the project), else the README's first setup or run
  heading outside code fences up to the next heading of the same level. The
  standards check "README has a setup or run section" uses the same rule.
- **Service logs read by absolute line number.** Offsets into the 2000-line
  ring buffer stopped advancing once it filled; the supervisor counts lines
  ever written, and readers pass that cursor back.
- **Check facts carry one result.** `not run yet`, `running`, `passing`, or
  `failing`, so a card can say "tests passing" without reading counts.
- **Attention means a decision.** Failing health reasons, parked fork syncs,
  and a blocked status count; standards drift and checks stale against HEAD
  stay in health and their own signals. Counting the backlog flagged nearly
  every project and ranked nothing.

## Safety

- **The API answers only to loopback.** It runs code on this machine
  (launchers, merges, pushes, deletions) and streams every log, so
  `api/access.py` serves only loopback `Host` names (DNS rebinding carries
  the attacker's name) and refuses any request or WebSocket whose `Origin` is
  present and not loopback (a cross-site page). No `Origin` (the CLI, curl,
  the runner's probe) passes, and the Bun dev server on another loopback port
  keeps working. The interactive listener binds only to loopback.
  `--allow-host` adds accepted host and origin names at that listener.
  `server.json` carries only the URL the CLI needs.
- **Remote fleet inventory uses a separate read-only, authenticated listener.**
  Opt-in `[snapshot]` settings in `<data_dir>/host.toml` (disabled by default;
  raw `token` keys forbidden with `hide_input_in_errors=True`) run a dedicated
  `FastAPI` app (`api/snapshot.py`, `docs_url=None`, `openapi_url=None`,
  uvicorn `access_log=False`, `proxy_headers=False`, `lifespan="off"`) mounting
  only `GET /api/fleet/snapshot`. It enforces `TrustedHostMiddleware` (no
  wildcards; explicit `allowed_hosts` required for non-loopback binds), rejects
  any `Origin` header (`403`), requires a single `Authorization: Bearer` token
  verified in constant time over UTF-8 bytes (`401` + `WWW-Authenticate: Bearer`),
  rejects WebSockets, query strings, and non-`GET` methods, and emits
  `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`. The bearer
  token is supplied only via `FORGE_DASHBOARD_SNAPSHOT_TOKEN`,
  `FORGE_DASHBOARD_SNAPSHOT_TOKEN_FILE`, or `snapshot.token_file` (owner-only
  regular file on POSIX), stripped from every child subprocess environment (and
  forwarded by the runner only to `api`), and popped from `os.environ` after
  loading. Enabling the listener automatically reserves `snapshot.port` against
  dynamic project-service allocation. `domain/fleet_snapshot.py` projects a
  bounded v1 snapshot (`FleetSnapshot`) with credential-free canonical Git
  origins (`<host>/<path>`), active bound service ports (`running`/`external`
  only), gate summaries, and deployment probe state while omitting local
  filesystem paths, notes, configs, and logs. Plaintext HTTP bearer auth is
  intended only over an encrypted/trusted network (such as WireGuard/Tailscale)
  or behind a local TLS reverse proxy.
- **Deployment health probes do not follow redirects by default.**
  `DeploymentHealth.follow_redirects` defaults to `false`, so a deployment
  behind SSO/forward-auth that returns `302` to a `200` login page is reported
  as `down` unless `follow_redirects = true` is explicitly opted into in
  `[[deployments]]`. Probes disable environment trust (`trust_env=False`),
  clear cookies between targets, stream headers without buffering unbounded
  bodies, and redact credentials from stored error strings.
- **Issue-driven agent runs get project tools, not a shell.** Delegated
  issues and dependency updates read text anyone can write, so those runs may
  edit files and run the project's own `uv`, `bun`, and `cargo` commands,
  never arbitrary shell, git, or the network.
- **Council proposals are pinned to an issue generation.** Enable Investigate
  issues under the repository's Claude automation policy on Linux with
  Bubblewrap and a Claude subscription signed in with local file credentials.
  Council reads a committed snapshot and recent issue candidates. Haiku and
  Sonnet investigate independently, then Sonnet composes a typed proposal.
  Each call needs quota admission and runs without tools, with a single HTTPS
  route to the provider. The dashboard rechecks the issue before publishing
  findings. Duplicates must match both title and body against a live issue in
  the same repository, open or closed within 30 days. Automatic close is
  limited to maintainer-authored issues whose verified duplicate target's title
  and body predate the report. High and critical automatic triage also need
  opt-in and the matching configured severity label applied by the maintainer in GitHub. Other
  consequential proposals wait for the maintainer in the Issues tab.
- **Landing is fast-forward or nothing.** A merged sync moves a checked-out
  branch only by `merge --ff-only` in a clean checkout; a rebased sync never
  lands into a checked-out branch, because that would reset the user's tree,
  and parks as ready to apply until the branch is checked out nowhere. A
  refusal carries git's own message instead of "commit or stash". Before
  anything lands, upstream must be an ancestor of the result.
- **Fork preview is a pure read.** `forks.preview` neither fetches nor
  touches state (it re-stamped the prediction, so a view following the forks
  state refetched it forever); `forks.refresh-status` is the explicit fetch.
- **Gates run in the checkout, behind a confirmation.** The point is to judge
  the working tree as it is, uncommitted edits included, and fixers rewrite
  it, so the click that starts them states that.
- **Pinned ports are reclaimed only from ourselves.** A listener on a pinned
  port is killed without asking only when it is inside the project and its
  `(pid, create time)` was recorded from this supervisor's own process tree;
  anything else blocks the service until the confirmed release action.
- **The default branch is resolved, not assumed.** The manifest's
  `default_branch` wins only when it is set explicitly; otherwise work starts
  from origin's HEAD, else the checked-out branch, and fails loudly when none
  exists.
- **Every agent or sync run is guarded.** An exception or cancellation after
  a run is recorded marks it failed (or parked) with the error instead of
  leaving it `running`; startup reconciles stored runs and removes worktree
  directories no run references.
- **Remote URLs are redacted where they are published.** Credentials in a
  remote's userinfo never reach state, the API, reports, or job logs; git
  commands keep using the remote by name.
- **User strings never become git options.** Revisions are verified with
  `rev-parse --verify --end-of-options`, remotes are checked against
  `git remote`, and every user value follows `--end-of-options` or `--`.

## WebUI

- **Design direction.** Swiss railway station information design (direction
  contract in `.impeccable/surfaces/`, system in `DESIGN.md`): a dark
  departure board owns the rail and the departures strip in both themes,
  signal red marks only failures and delays, and Archivo's width axis sets
  every time and count condensed and tabular. impeccable's interactive steps
  (picking a direction, approving comps) were answered from the spec, and the
  build is code-led: no generated imagery.
- **Self-building layouts.** The overview card places `ProjectSummary`
  fields by their `slot` hint and renders each through the schema renderer,
  and the table takes its default columns from `ProjectsState.projects`;
  settings forms come from each service's config schema; every action dialog
  comes from the action's input schema. A field added on the backend appears
  without a frontend edit.
- **One action dialog host.** Buttons, menus, and the command palette all call
  `useActionRunner`; a single `ActionDialogHost` owns the dialog, so a dialog
  outlives the menu that opened it. `input` fixes fields; `defaults` prefills
  fields the user may still edit (current settings).
- **Live queries follow service revisions.** `useAction(path, input,
  {live, follow})` keys react-query on the owning services' state revisions,
  so read-only views refetch when the server changes, with no polling and no
  second cache. The previous answer is kept while refetching, but never
  across a different input.
- **The URL is the view.** Overview search, filters, sort, and grouping live
  in the query string; a project's tab and a job's id live in the path; the
  production build uses absolute asset URLs so deep links load.
- **Preferences stay in the browser.** Theme, density, layout, saved views,
  and table columns persist in `localStorage`; favourites and status markers
  are server state because other surfaces (the CLI, reports) read them.
