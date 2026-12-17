import { describe, expect, test } from "bun:test";
import { cleanup, screen, waitFor, within } from "@testing-library/react";
import type { Schemas } from "@/api/client";
import { usePreferences } from "@/app/preferences";
import { makeEventsState } from "./activity-support";
import { makeScheduleEntry, makeSchedulerState } from "./app-support";
import { NOW_SECONDS } from "./constants";
import { makeProject, makeProjectsState } from "./factories";
import {
  makeComplianceCheck,
  makeComplianceReport,
  makeFork,
  makeForkRun,
  makeProjectStandards,
  makeServiceStatus,
  makeStandardsState,
} from "./fleet-support";
import { installHarness, type MockApi, mockApi, renderApp, seedStream } from "./harness";
import { makeJob, makeJobsState } from "./jobs-support";
import { makeDetail } from "./project-core-support";
import { DISCOVERY_CONFIG, makeBackup, makeGalleryState } from "./settings-support";

installHarness();

const CANARIES = [
  "SYNTH_PROJ_AURORA",
  "synth-aurora",
  "SYNTH_SUMMARY_AURORA",
  "synth-user-dir",
  "SYNTH_HOST_TITAN",
  "SYNTH_OS_KERNEL",
  "synth/secret-branch",
  "synth-upstream.invalid",
  "SYNTH_UPSTREAM_BRANCH",
  "SYNTH_COMMIT_SUBJECT",
  "synth_author_handle",
  "SYNTH_TAG_ALPHA",
  "SYNTH_STATUS_NOTE",
  "SYNTH_ATTENTION_MSG",
  "SYNTH_V1_DETAIL",
  "SYNTH_JOB_TITLE",
  "SYNTH_JOB_SUMMARY",
  "SYNTH_JOB_PROGRESS",
  "SYNTH_JOB_RESULT_SECRET",
  "SYNTH_LOG_SECRET",
  "SYNTH_NOTIF_TEXT",
  "SYNTH_ACTIVITY_TEXT",
  "SYNTH_NOTIF_ERR",
  "SYNTH_SVC_LABEL",
  "synth-svc.invalid",
  "SYNTH_SVC_DETAIL",
  "SYNTH_DEPLOY_LABEL",
  "synth-deploy.invalid",
  "SYNTH_GPU_MODEL",
  "SYNTH_DISK_MOUNT",
  "SYNTH_PROC_NAME",
  "SYNTH_RUN_NAME",
  "SYNTH_RUN_ID",
  "SYNTH_STEP_NAME",
  "SYNTH_HARNESS_NAME",
  "SYNTH_ISSUE_TITLE",
  "SYNTH_ISSUE_BODY",
  "SYNTH_COMMENT_AUTHOR",
  "SYNTH_COMMENT_BODY",
  "SYNTH_PR_TITLE",
  "SYNTH_PR_BRANCH",
  "SYNTH_CHECK_LABEL",
  "SYNTH_FAIL_TEST",
  "SYNTH_GATE_ID",
  "SYNTH_CI_WORKFLOW",
  "SYNTH_COV_PATH",
  "SYNTH_STD_DETAIL",
  "SYNTH_FORGE_SUBJECT",
  "SYNTH_METRIC_LABEL",
  "SYNTH_METRIC_UNIT",
  "SYNTH_METRIC_TEXT",
  "SYNTH_ACTION_LABEL",
  "SYNTH_ARTIFACT_PATH",
  "SYNTH_SESSION_PROMPT",
  "SYNTH_BRANCH_RUN_TITLE",
  "SYNTH_NOTE_SECRET",
  "SYNTH_BACKUP_NAME",
  "SYNTH_DISCOVERY_ROOT",
  "SYNTH_SAVED_VIEW",
  "SYNTH_HIDDEN_PROJ",
  "SYNTH_MANIFEST_ERR",
  "SYNTH_DIFF_LINE",
  "SYNTH_CONFLICT_FILE",
  "SYNTH_GALLERY_NOTE",
  "SYNTH_TOOL_NAME",
  "SYNTH_TOOL_INPUT",
  "SYNTH_TOOL_OUTPUT",
  "SYNTH_USER_PROMPT",
  "SYNTH_EDITOR_CMD",
  "synth-hidden",
  "synth-act",
  "abcdef12",
  "deadbeef",
  "stash@{0}",
  "SYNTH_CUSTOM_PROV",
  "SYNTH_UNKNOWN_REC",
  "SYNTH_FOLDER_CHILD",
] as const;

function findCanary(text: string | null | undefined): string | null {
  if (!text) return null;
  const lower = text.toLowerCase();
  for (const canary of CANARIES) {
    if (lower.includes(canary.toLowerCase())) return canary;
  }
  return null;
}

/**
 * Verify that ZERO identifying canary strings appear unblurred in visible DOM
 * text, form control values, or any accessible text / tooltip / URL surface.
 */
function assertNoUnblurredLeaks(context: string): void {
  const leaks: string[] = [];

  // 1. Browser tab title
  const titleMatch = findCanary(document.title);
  if (titleMatch) leaks.push(`[document.title] leaked "${titleMatch}" in "${document.title}"`);

  // 2. Visible DOM text nodes & accessible (non-aria-hidden) text nodes
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let current = walker.nextNode();
  while (current) {
    const text = current.nodeValue ?? "";
    const match = findCanary(text);
    if (match) {
      const parent = current.parentElement;
      const blurredAncestor = parent?.closest('[data-blurred="true"]');
      const ariaHiddenAncestor = parent?.closest('[aria-hidden="true"]');
      const isTextareaText = parent?.tagName === "TEXTAREA";
      if (!blurredAncestor) {
        leaks.push(
          `[visible text] unblurred "${match}" inside <${parent?.tagName ?? "?"}>: "${text.trim().slice(0, 80)}"`,
        );
      }
      if (!ariaHiddenAncestor && !isTextareaText) {
        leaks.push(
          `[accessible text] non-aria-hidden "${match}" inside <${parent?.tagName ?? "?"}>: "${text.trim().slice(0, 80)}"`,
        );
      }
    }
    current = walker.nextNode();
  }

  // 3. Elements: attributes, form values, aria-labelledby/describedby, <label>, SVG <title>, external href
  const elements = document.body.querySelectorAll<HTMLElement>("*");
  for (const el of elements) {
    for (const attr of ["aria-label", "aria-description", "title", "placeholder", "alt"]) {
      const val = el.getAttribute(attr);
      const match = findCanary(val);
      if (match) {
        leaks.push(`[attr ${attr}] leaked "${match}" on <${el.tagName}>: "${val?.slice(0, 80)}"`);
      }
    }

    if (el.tagName === "A") {
      const href = el.getAttribute("href");
      if (href && /^https?:\/\//i.test(href)) {
        const match = findCanary(href);
        if (match) leaks.push(`[external href] leaked "${match}" on <a>: "${href}"`);
      }
    }

    if (el.tagName.toLowerCase() === "title") {
      const match = findCanary(el.textContent);
      if (match) leaks.push(`[svg <title>] leaked "${match}": "${el.textContent?.slice(0, 80)}"`);
    }

    if (el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement) {
      const match = findCanary(el.value);
      if (match && el.getAttribute("data-blurred") !== "true") {
        leaks.push(
          `[form value] unblurred "${match}" on <${el.tagName} id="${el.id}">: "${el.value.slice(0, 80)}"`,
        );
      }
    }

    // W3C AccName traverses aria-hidden subtrees when referenced by aria-labelledby/describedby.
    for (const refAttr of ["aria-labelledby", "aria-describedby"]) {
      const ids = el.getAttribute(refAttr);
      if (!ids) continue;
      for (const id of ids.split(/\s+/).filter(Boolean)) {
        const refEl = document.getElementById(id);
        const match = findCanary(refEl?.textContent);
        if (match) {
          leaks.push(
            `[${refAttr} -> #${id}] leaked "${match}" on <${el.tagName}> via "${refEl?.textContent?.trim().slice(0, 80)}"`,
          );
        }
      }
    }

    if (el.tagName === "LABEL") {
      const targetId = el.getAttribute("for");
      const control = targetId
        ? document.getElementById(targetId)
        : el.querySelector("input, textarea, select, button");
      const hasOverride = Boolean(control?.getAttribute("aria-label"));
      if (control && !hasOverride) {
        const match = findCanary(el.textContent);
        if (match) {
          leaks.push(
            `[<label>] leaked "${match}" into control <${control.tagName}> via "${el.textContent?.trim().slice(0, 80)}"`,
          );
        }
      }
    }
  }

  expect(leaks, `Leaks on ${context}:\n${leaks.join("\n")}`).toEqual([]);
}

/** Verify a structural label/count/status is visible, unblurred, and accessible. */
function assertReadableStructuralText(text: string | RegExp): void {
  const matches = screen.getAllByText(text);
  const readable = matches.some(
    (node) => !node.closest('[data-blurred="true"]') && !node.closest('[aria-hidden="true"]'),
  );
  expect(readable, `Expected readable structural text matching ${String(text)}`).toBe(true);
}

function makeCanaryProject(): Schemas["ProjectSummary"] {
  return makeProject("synth-aurora", {
    name: "SYNTH_PROJ_AURORA",
    summary: "SYNTH_SUMMARY_AURORA",
    path: "/synth-user-dir/code/synth-aurora",
    machine: "SYNTH_HOST_TITAN",
    tags: ["SYNTH_TAG_ALPHA"],
    languages: ["python", "typescript"],
    favorite: true,
    status: "blocked",
    status_note: "SYNTH_STATUS_NOTE",
    health: {
      level: "failing",
      reasons: [{ source: "ci", level: "failing", message: "SYNTH_ATTENTION_MSG" }],
    },
    v1: {
      done: 3,
      total: 4,
      percent: 75,
      milestones_done: 3,
      milestones_total: 4,
      next_milestone: "SYNTH_V1_DETAIL",
      target_date: null,
      days_left: 5,
      caption: "3/4 · 5d left",
      detail: "next: SYNTH_V1_DETAIL",
    },
    checks: {
      result: "failing",
      passed: 2,
      failed: 1,
      total: 3,
      tests_passed: 40,
      tests_failed: 1,
      ran_at: NOW_SECONDS - 120,
      duration_s: 12,
      sha: "abcdef12",
      stale: false,
      coverage_percent: 92,
    },
    ci: {
      conclusion: "failure",
      workflows: 2,
      failing_workflows: ["SYNTH_CI_WORKFLOW"],
      last_run_at: NOW_SECONDS - 300,
      last_run_url: "https://synth-upstream.invalid/runs/1",
      open_pr_checks: "failing",
    },
    issues: {
      github: "ok",
      repo: "synth-org/synth-aurora",
      open_issues: 4,
      open_prs: 2,
      top_labels: ["SYNTH_TAG_ALPHA"],
      newest_issue: "SYNTH_ISSUE_TITLE",
      html_url: "https://synth-upstream.invalid/synth-org/synth-aurora",
      milestone_open: 1,
      milestone_closed: 3,
    },
    git: {
      branch: "synth/secret-branch",
      head_sha: "abcdef123456",
      dirty: 2,
      ahead: 1,
      behind: 0,
      unpushed: 1,
      stashes: 1,
      last_commit_at: NOW_SECONDS - 60,
      last_worktree_change_at: NOW_SECONDS - 30,
      origin_url: "https://synth-upstream.invalid/synth-org/synth-aurora.git",
      github_repo: "synth-org/synth-aurora",
      has_upstream_remote: true,
    },
    fork: {
      is_fork: true,
      upstream: "synth-upstream.invalid/upstream/aurora",
      behind_upstream: 3,
      ahead_of_upstream: 1,
      last_sync: "conflict",
      last_sync_at: NOW_SECONDS - 600,
      next_sync_at: NOW_SECONDS + 3600,
    },
    standards: {
      passing: 4,
      total: 5,
      failing: ["pinned-hooks"],
      drift: true,
      forge_commits_behind: 2,
    },
    services: [
      {
        id: "web",
        label: "SYNTH_SVC_LABEL",
        state: "running",
        address: "synth-svc.invalid:8080",
        url: "http://synth-svc.invalid:8080",
        machine: "SYNTH_HOST_TITAN",
      },
    ],
    deployments: [
      {
        id: "prod",
        label: "SYNTH_DEPLOY_LABEL",
        url: "https://synth-deploy.invalid",
        machine: "SYNTH_HOST_TITAN",
        environment: "production",
        health: "up",
      },
    ],
    metrics: [
      {
        id: "latency",
        label: "SYNTH_METRIC_LABEL",
        display: "number",
        unit: "SYNTH_METRIC_UNIT",
        value: 42,
        status: "ok",
        history: [10, 25, 42],
        error: null,
      },
      {
        id: "note",
        label: "SYNTH_METRIC_LABEL 2",
        display: "text",
        unit: null,
        value: "SYNTH_METRIC_TEXT",
        status: null,
        history: [],
        error: null,
      },
    ],
    attention: [{ source: "ci", level: "bad", message: "SYNTH_ATTENTION_MSG" }],
  });
}

function setupSyntheticWorld(api: MockApi): () => void {
  const project = makeCanaryProject();
  const detail = makeDetail(project, {
    has_manifest_file: true,
    is_git: true,
    settings: { hidden: false, editor_command: ["SYNTH_EDITOR_CMD", "--wait"] },
    links: {
      github: "https://synth-upstream.invalid/synth-org/synth-aurora",
      homepage: "https://synth-deploy.invalid",
      docs: "https://synth-deploy.invalid/docs",
    },
    manifest_issues: [{ location: "project.name", line: 3, message: "SYNTH_MANIFEST_ERR" }],
    manifest: {
      schema: 1,
      project: {
        id: "synth-aurora",
        name: "SYNTH_PROJ_AURORA",
        summary: "SYNTH_SUMMARY_AURORA",
        kind: "service",
        languages: ["python"],
        tags: ["SYNTH_TAG_ALPHA"],
        default_branch: "synth/secret-branch",
        homepage: null,
        docs: null,
      },
      v1: {
        source: "milestones",
        target_date: null,
        github_milestone: null,
        milestones: [],
      },
      requirements: null,
      checks: [],
      services: [],
      deployments: [
        {
          id: "prod",
          label: "SYNTH_DEPLOY_LABEL",
          url: "https://synth-deploy.invalid",
          machine: "SYNTH_HOST_TITAN",
          environment: "production",
          health: null,
        },
      ],
      metrics: [
        {
          id: "latency",
          label: "SYNTH_METRIC_LABEL",
          description: "SYNTH_METRIC_TEXT",
          display: "number",
          unit: "SYNTH_METRIC_UNIT",
          interval_s: 300,
          pinned: true,
          source: { kind: "command", argv: ["echo", "1"], cwd: "", timeout_s: 30 },
          thresholds: { warn_above: 50, fail_above: 90, warn_below: null, fail_below: null },
        },
      ],
      actions: [],
      launch: null,
      forge: null,
    },
  });

  const runningJob = makeJob("job-1", {
    status: "running",
    title: "SYNTH_JOB_TITLE",
    project_id: "synth-aurora",
    progress: 0.6,
    progress_label: "SYNTH_JOB_PROGRESS",
    summary: "SYNTH_JOB_SUMMARY",
    started_at: NOW_SECONDS - 45,
  });
  const doneJob = makeJob("job-2", {
    status: "failed",
    title: "SYNTH_JOB_TITLE done",
    project_id: "synth-aurora",
    summary: "SYNTH_JOB_SUMMARY",
    error: "SYNTH_ATTENTION_MSG",
    ended_at: NOW_SECONDS - 10,
  });
  const parkedForkRun = makeForkRun("fork-run-1", "synth-aurora", {
    state: "conflict",
    branch: "synth/secret-branch",
    upstream_ref: "upstream/SYNTH_UPSTREAM_BRANCH",
    target_branch: "synth/secret-branch",
    conflicted_files: ["SYNTH_CONFLICT_FILE"],
    detail: "SYNTH_ATTENTION_MSG",
  });
  const branchRun: Schemas["BranchRun"] = {
    id: 7,
    project_id: "synth-aurora",
    kind: "delegate",
    title: "SYNTH_BRANCH_RUN_TITLE",
    branch: "synth/secret-branch",
    worktree: "/synth-user-dir/worktrees/synth-aurora",
    base_branch: "SYNTH_UPSTREAM_BRANCH",
    base_sha: "abcdef1234567890",
    state: "ready",
    created_at: NOW_SECONDS - 300,
    updated_at: NOW_SECONDS - 120,
    job_id: "job-1",
    issue_generation: null,
    checked_sha: "abcdef1234567890",
    agent_run_ids: ["agent-run-1"],
    summary: "SYNTH_SUMMARY_AURORA",
    checks: [{ check_id: "c1", label: "SYNTH_CHECK_LABEL", outcome: "passed" }],
    files_changed: 2,
    diffstat: "",
    pr_url: "https://synth-upstream.invalid/pull/9",
    error: null,
    agent_attempts: 1,
    compliance_before: { passing: 4, total: 5 },
    compliance_after: { passing: 5, total: 5 },
    still_failing: ["SYNTH_STD_DETAIL"],
    deterministic_fixes: [],
    hooks_installed: true,
    review: {
      base_sha: "abcdef1234567890",
      head_sha: "1234567890abcdef",
      status: "completed",
      verdict: "SYNTH_COMMENT_BODY",
      error: null,
    },
  };

  const seed = () =>
    seedStream({
      projects: makeProjectsState([project], { hidden: ["synth-hidden"] }),
      discovery: {
        scan: {
          running: false,
          directories: 4,
          found: 1,
          current: "/synth-user-dir/code",
          started_at: NOW_SECONDS - 60,
          finished_at: NOW_SECONDS - 30,
          duration_s: 30,
        },
        scanned_at: NOW_SECONDS - 30,
        candidates: [],
        forge_repo: "/synth-user-dir/forge",
        forge_repo_source: "configured",
        watching: 1,
      },
      scheduler: makeSchedulerState([
        makeScheduleEntry("sched-1", {
          title: "SYNTH_JOB_TITLE",
          project_id: "synth-aurora",
          next_run_at: NOW_SECONDS + 900,
        }),
      ]),
      jobs: makeJobsState([runningJob, doneJob]),
      forks: {
        forks: [
          makeFork("synth-aurora", {
            is_fork: true,
            upstream_url: "https://synth-upstream.invalid/org/aurora",
            upstream_branch: "SYNTH_UPSTREAM_BRANCH",
            target_branch: "synth/secret-branch",
            behind: 3,
            ahead: 1,
            prediction: {
              clean: false,
              conflicted_files: ["SYNTH_CONFLICT_FILE"],
              checked_at: NOW_SECONDS - 60,
            },
            last_run: parkedForkRun,
            next_sync_at: NOW_SECONDS + 1800,
            error: "SYNTH_ATTENTION_MSG",
          }),
        ],
      },
      standards: makeStandardsState(
        [
          makeProjectStandards("synth-aurora", {
            report: makeComplianceReport([
              {
                ...makeComplianceCheck("hooks", "fail", "Pinned hooks"),
                detail: "SYNTH_STD_DETAIL",
                diff: "-old\n+SYNTH_DIFF_LINE",
              },
            ]),
            forge_commits_since: [
              {
                short_sha: "deadbeef",
                subject: "SYNTH_FORGE_SUBJECT",
                committed_at: NOW_SECONDS - 500,
              },
            ],
            behind: 1,
          }),
        ],
        {
          forge_repo: "/synth-user-dir/forge",
          forge_head: "deadbeef12345678",
          forge_head_subject: "SYNTH_FORGE_SUBJECT",
        },
      ),
      services: {
        services: [
          makeServiceStatus("synth-aurora", "web", {
            label: "SYNTH_SVC_LABEL",
            state: "running",
            host: "synth-svc.invalid",
            port: 8080,
            url: "http://synth-svc.invalid:8080",
            machine: "SYNTH_HOST_TITAN",
            detail: "SYNTH_SVC_DETAIL",
            started_at: NOW_SECONDS - 120,
          }),
        ],
        deployments: [
          {
            project_id: "synth-aurora",
            deployment_id: "prod",
            label: "SYNTH_DEPLOY_LABEL",
            url: "https://synth-deploy.invalid",
            machine: "SYNTH_HOST_TITAN",
            environment: "production",
            health: "up",
            status_code: 200,
            checked_at: NOW_SECONDS - 30,
            error: null,
          },
        ],
      },
      machine: {
        hostname: "SYNTH_HOST_TITAN",
        operating_system: "SYNTH_OS_KERNEL",
        cpu_count: 16,
        cpu_percent: 34,
        ram_used: 8 * 1024 ** 3,
        ram_total: 32 * 1024 ** 3,
        gpus: [
          {
            name: "SYNTH_GPU_MODEL",
            load_percent: 12,
            memory_used: 2 * 1024 ** 3,
            memory_total: 16 * 1024 ** 3,
          },
        ],
        gpu_error: null,
        disks: [
          {
            mount: "/SYNTH_DISK_MOUNT",
            free: 120 * 1024 ** 3,
            total: 500 * 1024 ** 3,
            project_ids: ["synth-aurora"],
          },
        ],
        ports: [
          {
            port: 8080,
            address: "synth-svc.invalid",
            pid: 4321,
            process: "SYNTH_PROC_NAME",
            project_id: "synth-aurora",
          },
        ],
        conflicts: [
          { port: 8080, kind: "claimed-by-projects", pids: [4321], project_ids: ["synth-aurora"] },
        ],
        hardware_sampled_at: NOW_SECONDS - 15,
        ports_sampled_at: NOW_SECONDS - 15,
      },
      forge_runs: {
        forge_repo: "/synth-user-dir/forge",
        notice: null,
        roots: [{ path: "/synth-user-dir/runs", origin: "configured", exists: true, projects: 1 }],
        runs: [
          {
            name: "SYNTH_RUN_NAME",
            root: "/synth-user-dir/runs",
            run_id: "SYNTH_RUN_ID",
            exit_reason: "ok",
            run_manifest_problem: null,
            steps: [
              {
                stem: "01-plan",
                index: 1,
                name: "SYNTH_STEP_NAME",
                ok: true,
                exit_reason: "ok",
                skip_reason: null,
                exit_code: 0,
                timed_out: false,
                started_at: NOW_SECONDS - 200,
                duration_s: 15,
                harness: "SYNTH_HARNESS_NAME",
                command: "echo",
                workspace: "/synth-user-dir/work",
                workspace_exists: true,
                stdout_bytes: 128,
                stderr_bytes: 0,
              },
            ],
            unreadable: [],
            total_duration_s: 15,
            last_activity: NOW_SECONDS - 100,
          },
        ],
        refreshed_at: NOW_SECONDS - 20,
      },
      events: makeEventsState({
        unread: 1,
        notification_failures: 1,
        last_notification_error: "SYNTH_NOTIF_ERR",
      }),
      checks: {
        projects: [
          {
            project_id: "synth-aurora",
            checks: [
              {
                check_id: "unit",
                label: "SYNTH_CHECK_LABEL",
                stage: "commit",
                outcome: "failed",
                exit_code: 1,
                tests: 10,
                failures: 1,
                errors: 0,
                skipped: 0,
                duration_s: 4.5,
                sha: "abcdef123456",
                dirty: false,
                on_head: true,
                ran_at: NOW_SECONDS - 90,
                stale: false,
                job_id: "job-2",
              },
            ],
            gates: [{ id: "SYNTH_GATE_ID", name: "SYNTH_CHECK_LABEL", stages: ["pre-commit"] }],
            gates_error: null,
            coverage: {
              path: "/synth-user-dir/coverage/SYNTH_COV_PATH.xml",
              format: "cobertura",
              percent: 91.5,
              lines_covered: 915,
              lines_total: 1000,
              measured_at: NOW_SECONDS - 90,
            },
            settings: { schedule: { kind: "manual" }, on_head: false },
          },
        ],
      },
      git: {
        repos: [
          {
            project_id: "synth-aurora",
            branch: "synth/secret-branch",
            head: "abcdef123456",
            upstream: "origin/SYNTH_UPSTREAM_BRANCH",
            dirty: 1,
            ahead: 2,
            behind: 1,
            unpushed: 2,
            stashes: 1,
            last_commit_subject: "SYNTH_COMMIT_SUBJECT",
            last_commit_at: NOW_SECONDS - 100,
            last_worktree_change_at: NOW_SECONDS - 50,
            remotes: { origin: "https://synth-upstream.invalid/synth-org/synth-aurora.git" },
            refreshed_at: NOW_SECONDS - 10,
            error: null,
          },
        ],
      },
      metrics: {
        projects: [
          {
            project_id: "synth-aurora",
            metrics: [
              {
                metric_id: "latency",
                label: "SYNTH_METRIC_LABEL",
                display: "number",
                unit: "SYNTH_METRIC_UNIT",
                pinned: true,
                value: 42,
                status: "ok",
                detail: "SYNTH_METRIC_TEXT",
                error: null,
                read_at: NOW_SECONDS - 60,
                interval_s: 300,
              },
            ],
            interval_overrides: {},
          },
        ],
      },
      actions: {
        projects: [
          {
            project_id: "synth-aurora",
            actions: [
              {
                id: "synth-act",
                label: "SYNTH_ACTION_LABEL",
                description: "SYNTH_SUMMARY_AURORA",
                params: null,
                confirm: false,
                danger: true,
                requires_service: "SYNTH_SVC_LABEL",
              },
            ],
          },
        ],
      },
      settings: {
        backups: [makeBackup("SYNTH_BACKUP_NAME.sqlite3")],
      },
      gallery: makeGalleryState({
        notes: "SYNTH_GALLERY_NOTE",
        commit: "abcdef1",
        link: "https://synth-deploy.invalid",
        location: "/synth-user-dir/gallery",
      }),
    });

  api
    .config("discovery", {
      ...DISCOVERY_CONFIG,
      roots: ["/SYNTH_DISCOVERY_ROOT"],
      forge_repo: "/SYNTH_DISCOVERY_ROOT/forge",
    })
    .action("/api/services/projects/actions/detail", detail)
    .action("/api/services/projects/actions/list-all", {
      projects: [makeProject("synth-hidden", { name: "SYNTH_HIDDEN_PROJ" })],
    })
    .action("/api/services/projects/actions/launch-guide", {
      source: "readme",
      markdown:
        "# SYNTH_PROJ_AURORA\n\nRun [app](https://synth-deploy.invalid) in SYNTH_SUMMARY_AURORA.",
      path: "/synth-user-dir/README.md",
      primary_service: "web",
      problem: null,
    })
    .action("/api/services/projects/actions/notes", {
      markdown: "## Notes\n\nSYNTH_NOTE_SECRET",
      updated_at: NOW_SECONDS - 100,
    })
    .action("/api/services/services/actions/logs", {
      lines: ["SYNTH_LOG_SECRET booted on synth-svc.invalid"],
      first_offset: 0,
      next_offset: 1,
      total: 1,
    })
    .action("/api/services/jobs/actions/history", { jobs: [doneJob] })
    .action("/api/services/jobs/actions/get", {
      job: runningJob,
      result: { secret: "SYNTH_JOB_RESULT_SECRET" },
    })
    .action("/api/services/jobs/actions/log", {
      job_id: "job-1",
      offset: 0,
      next_offset: 1,
      lines: ["SYNTH_LOG_SECRET line 1"],
      done: true,
    })
    .action("/api/services/events/actions/notifications", {
      notifications: [
        {
          id: 1,
          ts: NOW_SECONDS - 30,
          kind: "ci-failure",
          severity: "error",
          project_id: "synth-aurora",
          title: "SYNTH_NOTIF_TEXT",
          read: false,
        },
      ],
      unread: 1,
      next_before_id: null,
    })
    .action("/api/services/events/actions/activity", {
      entries: [
        {
          id: 1,
          ts: NOW_SECONDS - 40,
          service: "git",
          type: "git.commit",
          project_id: "synth-aurora",
          severity: "info",
          title: "SYNTH_ACTIVITY_TEXT",
          data: {},
        },
      ],
      next_before: null,
      next_before_id: null,
    })
    .action("/api/services/checks/actions/history", {
      check_id: "unit",
      pass_rate: 0.5,
      points: [
        {
          ran_at: NOW_SECONDS - 300,
          outcome: "passed",
          duration_s: 3.2,
          tests: 10,
          failures: 0,
          sha: "abcdef12",
          dirty: false,
        },
        {
          ran_at: NOW_SECONDS - 90,
          outcome: "failed",
          duration_s: 4.5,
          tests: 10,
          failures: 1,
          sha: "abcdef12",
          dirty: false,
        },
      ],
    })
    .action("/api/services/checks/actions/latest", {
      run: {
        check_id: "unit",
        label: "SYNTH_CHECK_LABEL",
        stage: "test",
        outcome: "failed",
        exit_code: 1,
        tests: 10,
        failures: 1,
        errors: 0,
        skipped: 0,
        duration_s: 4.5,
        sha: "abcdef12",
        dirty: false,
        on_head: true,
        ran_at: NOW_SECONDS - 90,
        stale: false,
        job_id: "job-2",
      },
      report: {
        tests: 10,
        failures: 1,
        errors: 0,
        skipped: 0,
        duration_s: 4.5,
        failed: [
          {
            suite: "SYNTH_CHECK_LABEL",
            name: "SYNTH_FAIL_TEST",
            kind: "failure",
            message: "SYNTH_ATTENTION_MSG",
            detail: "SYNTH_LOG_SECRET",
          },
        ],
      },
      log_tail: ["SYNTH_LOG_SECRET"],
    })
    .action("/api/services/github/actions/runs", {
      repo: "synth-org/synth-aurora",
      workflows: [],
      runs: [
        {
          id: 501,
          workflow: "SYNTH_CI_WORKFLOW",
          workflow_id: 1,
          number: 12,
          attempt: 1,
          event: "push",
          branch: "synth/secret-branch",
          sha: "abcdef12",
          title: "SYNTH_COMMIT_SUBJECT",
          outcome: "failure",
          started_at: NOW_SECONDS - 300,
          duration_s: 60,
          html_url: "https://synth-upstream.invalid/runs/501",
        },
      ],
    })
    .action("/api/services/github/actions/run", {
      run: {
        id: 501,
        workflow: "SYNTH_CI_WORKFLOW",
        workflow_id: 1,
        number: 12,
        attempt: 1,
        event: "push",
        branch: "synth/secret-branch",
        sha: "abcdef12",
        title: "SYNTH_COMMIT_SUBJECT",
        outcome: "failure",
        started_at: NOW_SECONDS - 300,
        duration_s: 60,
        html_url: "https://synth-upstream.invalid/runs/501",
      },
      jobs: [
        {
          id: 901,
          name: "SYNTH_CHECK_LABEL",
          outcome: "failure",
          started_at: NOW_SECONDS - 300,
          duration_s: 60,
          logs_url: "https://synth-upstream.invalid/logs/901",
          steps: [{ number: 1, name: "SYNTH_STEP_NAME", outcome: "failure" }],
        },
      ],
    })
    .action("/api/services/github/actions/issues", {
      repo: "synth-org/synth-aurora",
      truncated: false,
      issues: [
        {
          number: 11,
          title: "SYNTH_ISSUE_TITLE",
          state: "open",
          author: "synth_author_handle",
          labels: ["SYNTH_TAG_ALPHA"],
          assignees: [],
          milestone: "SYNTH_V1_DETAIL",
          comments: 1,
          created_at: NOW_SECONDS - 1000,
          updated_at: NOW_SECONDS - 200,
          html_url: "https://synth-upstream.invalid/issues/11",
        },
      ],
    })
    .action("/api/services/github/actions/issue", {
      issue: {
        number: 11,
        title: "SYNTH_ISSUE_TITLE",
        state: "open",
        author: "synth_author_handle",
        labels: ["SYNTH_TAG_ALPHA"],
        assignees: [],
        milestone: "SYNTH_V1_DETAIL",
        comments: 1,
        created_at: NOW_SECONDS - 1000,
        updated_at: NOW_SECONDS - 200,
        html_url: "https://synth-upstream.invalid/issues/11",
      },
      body: "SYNTH_ISSUE_BODY",
      comments: [
        {
          id: 1,
          author: "SYNTH_COMMENT_AUTHOR",
          body: "SYNTH_COMMENT_BODY",
          created_at: NOW_SECONDS - 500,
          html_url: "https://synth-upstream.invalid/issues/11#1",
        },
      ],
      comments_truncated: false,
    })
    .action("/api/services/github/actions/pulls", {
      repo: "synth-org/synth-aurora",
      pulls: [
        {
          number: 22,
          title: "SYNTH_PR_TITLE",
          author: "synth_author_handle",
          draft: false,
          head_branch: "SYNTH_PR_BRANCH",
          base_branch: "SYNTH_UPSTREAM_BRANCH",
          head_sha: "abcdef12",
          checks: "passing",
          created_at: NOW_SECONDS - 500,
          updated_at: NOW_SECONDS - 100,
          html_url: "https://synth-upstream.invalid/pull/22",
        },
      ],
    })
    .action("/api/services/github/actions/releases", {
      repo: "synth-org/synth-aurora",
      releases: [
        {
          id: 1,
          tag: "SYNTH_TAG_ALPHA",
          name: "SYNTH_PROJ_AURORA v1",
          draft: false,
          prerelease: false,
          published_at: NOW_SECONDS - 86400,
          body: "",
          html_url: "https://synth-upstream.invalid/releases/1",
        },
      ],
      tags: [],
    })
    .action("/api/services/agents/actions/issue-lifecycle", {
      council_enabled: true,
      issue: null,
      lifecycle: {
        ref: { repo: "synth-org/synth-aurora", number: 11, generation: 1 },
        stage: "proposed",
        proposal: {
          summary: "SYNTH_SUMMARY_AURORA",
          disposition: "triage",
          comment: "SYNTH_COMMENT_BODY",
          severity: "high",
          effort: "small",
          duplicate_of: 3,
          evidence: "SYNTH_STD_DETAIL",
        },
        approval: null,
        vouch_key: null,
        job_id: null,
        branch_run_id: null,
        attempts: 1,
        failure: null,
      },
    })
    .action("/api/services/git/actions/changes", {
      branch: "synth/secret-branch",
      files: [
        { path: "src/SYNTH_CONFLICT_FILE", kind: "modified", staged: false, original_path: null },
      ],
    })
    .action("/api/services/git/actions/diff", {
      diff: "diff --git a/src/SYNTH_CONFLICT_FILE b/src/SYNTH_CONFLICT_FILE\n--- a/src/SYNTH_CONFLICT_FILE\n+++ b/src/SYNTH_CONFLICT_FILE\n@@ -1 +1 @@\n-old\n+SYNTH_DIFF_LINE\n",
    })
    .action("/api/services/git/actions/commits", {
      commits: [
        {
          sha: "abcdef1234567890",
          short_sha: "abcdef12",
          author: "synth_author_handle",
          committed_at: NOW_SECONDS - 100,
          subject: "SYNTH_COMMIT_SUBJECT",
          files_changed: 2,
          insertions: 10,
          deletions: 3,
        },
      ],
    })
    .action("/api/services/git/actions/branches", {
      branches: [
        {
          name: "synth/secret-branch",
          current: true,
          upstream: "origin/SYNTH_UPSTREAM_BRANCH",
          ahead: 1,
          behind: 0,
          gone: false,
          committed_at: NOW_SECONDS - 100,
          subject: "SYNTH_COMMIT_SUBJECT",
        },
      ],
    })
    .action("/api/services/git/actions/worktrees", {
      worktrees: [
        {
          path: "/synth-user-dir/code/synth-aurora",
          branch: "synth/secret-branch",
          head: "abcdef12",
          detached: false,
          locked: false,
          prunable: false,
          dashboard_owned: false,
        },
      ],
    })
    .action("/api/services/git/actions/stashes", {
      stashes: [
        { name: "stash@{0}", created_at: NOW_SECONDS - 200, message: "SYNTH_COMMIT_SUBJECT" },
      ],
    })
    .action("/api/services/git/actions/tags", {
      tags: [{ name: "SYNTH_TAG_ALPHA", created_at: NOW_SECONDS - 86400, short_sha: "abcdef12" }],
      commits_since_latest: 4,
    })
    .action("/api/services/forks/actions/preview", {
      status: makeFork("synth-aurora", {
        is_fork: true,
        upstream_url: "https://synth-upstream.invalid/org/aurora",
        upstream_branch: "SYNTH_UPSTREAM_BRANCH",
        target_branch: "synth/secret-branch",
        behind: 3,
        ahead: 1,
      }),
      commits: [
        {
          short_sha: "abcdef12",
          subject: "SYNTH_COMMIT_SUBJECT",
          author: "synth_author_handle",
          committed_at: NOW_SECONDS - 200,
        },
      ],
      files: [{ status: "M", path: "SYNTH_CONFLICT_FILE" }],
    })
    .action("/api/services/forks/actions/history", { runs: [parkedForkRun] })
    .action("/api/services/forks/actions/run-diff", {
      run: parkedForkRun,
      against: "target",
      diff: "diff --git a/SYNTH_CONFLICT_FILE b/SYNTH_CONFLICT_FILE\n--- a/SYNTH_CONFLICT_FILE\n+++ b/SYNTH_CONFLICT_FILE\n@@ -1 +1 @@\n-old\n+SYNTH_DIFF_LINE\n",
    })
    .action("/api/services/metrics/actions/history", {
      metric_id: "latency",
      points: [
        { read_at: NOW_SECONDS - 600, value: 30, status: "ok", error: null },
        { read_at: NOW_SECONDS - 60, value: 42, status: "ok", error: null },
      ],
    })
    .action("/api/services/actions/actions/artifact-sizes", {
      project_id: "synth-aurora",
      total_bytes: 4096,
      artifacts: [{ path: "dist/SYNTH_ARTIFACT_PATH", kind: "build", size_bytes: 4096 }],
    })
    .action("/api/services/discovery/actions/browse", {
      path: "/SYNTH_DISCOVERY_ROOT",
      parent: "/synth-user-dir",
      entries: [
        {
          name: "SYNTH_FOLDER_CHILD",
          path: "/SYNTH_DISCOVERY_ROOT/SYNTH_FOLDER_CHILD",
          is_project: true,
        },
      ],
    })
    .action("/api/services/agents/actions/sessions", {
      processes: [
        {
          pid: 999,
          provider: "codex",
          started_at: NOW_SECONDS - 60,
          cwd: "/synth-user-dir/code",
        },
      ],
      sessions: [
        {
          id: "sess-1",
          provider: "codex",
          start: NOW_SECONDS - 600,
          end: NOW_SECONDS - 300,
          duration_s: 300,
          first_prompt: "SYNTH_SESSION_PROMPT",
          cwd: "/synth-user-dir/code",
          message_count: 8,
          transcript_path: "/synth-user-dir/transcript.jsonl",
        },
      ],
    })
    .action("/api/services/agents/actions/runs", {
      runs: [
        {
          id: "agent-run-1",
          job_id: "job-1",
          kind: "delegate",
          provider: "claude",
          project_id: "synth-aurora",
          started_at: NOW_SECONDS - 200,
          ended_at: NOW_SECONDS - 100,
          model: "SYNTH_HARNESS_NAME",
          outcome: "succeeded",
          exit_code: 0,
          cost_usd: 0.12,
          turns: 4,
          duration_ms: 10000,
          transcript_path: "/synth-user-dir/agent.jsonl",
        },
      ],
    })
    .action("/api/services/agents/actions/transcript", {
      run_id: "agent-run-1",
      prompt: "SYNTH_SESSION_PROMPT",
      records: [
        { type: "system", model: "SYNTH_HARNESS_NAME", cwd: "/synth-user-dir/code" },
        { type: "system", provider: "SYNTH_CUSTOM_PROV", cwd: "/synth-user-dir/code" },
        { type: "assistant", message: { content: [{ type: "text", text: "SYNTH_COMMENT_BODY" }] } },
        { type: "user", message: { content: [{ type: "text", text: "SYNTH_USER_PROMPT" }] } },
        {
          type: "assistant",
          message: {
            content: [
              {
                type: "tool_use",
                name: "mcp__SYNTH_TOOL_NAME__read",
                input: { q: "SYNTH_TOOL_INPUT" },
              },
            ],
          },
        },
        {
          type: "user",
          message: {
            content: [{ type: "tool_result", content: "SYNTH_TOOL_OUTPUT", is_error: false }],
          },
        },
        { type: "custom_event", detail: "SYNTH_UNKNOWN_REC" },
        { type: "result", subtype: "success", num_turns: 1, result: "SYNTH_SUMMARY_AURORA" },
      ],
      next_offset: 8,
      done: true,
    })
    .action("/api/services/agents/actions/branch-runs", { runs: [branchRun] })
    .action("/api/services/forge_runs/actions/step-output", {
      which: "stdout",
      lines: ["SYNTH_LOG_SECRET step line"],
      offset: 0,
      total_lines: 1,
      size_bytes: 28,
    });
  return seed;
}

describe("screenshot mode blurs identifying details on every page", () => {
  test("Overview (grid, table, root grouping, filter tags, saved views, search query)", async () => {
    const api = mockApi();
    usePreferences.setState({
      savedViews: [{ name: "SYNTH_SAVED_VIEW", query: "?failing=1" }],
    });
    const seed = setupSyntheticWorld(api);
    const { user, location } = renderApp(
      "/?group=root&q=SYNTH_PROJ_AURORA&tag=SYNTH_TAG_ALPHA&screenshot=1",
    );
    seed();
    await screen.findAllByText("SYNTH_PROJ_AURORA");

    assertNoUnblurredLeaks("Overview grid");
    assertReadableStructuralText("Screenshot mode");
    assertReadableStructuralText("failing");

    // Open Filter menu, check tag facet redaction, and toggle a filter to prove ?screenshot=1 is preserved
    await user.click(screen.getByRole("button", { name: "Filters" }));
    await screen.findAllByText("SYNTH_TAG_ALPHA");
    assertNoUnblurredLeaks("Overview filter menu");
    await user.click(screen.getByRole("checkbox", { name: "Failing" }));
    await waitFor(() => expect(location()).toContain("screenshot=1"));
    assertNoUnblurredLeaks("Overview filter toggled");
    await user.keyboard("{Escape}");

    // Open Saved views dropdown
    await user.click(screen.getByRole("button", { name: /Views/ }));
    await screen.findAllByText("SYNTH_SAVED_VIEW");
    assertNoUnblurredLeaks("Overview saved views");
    await user.keyboard("{Escape}");

    // Switch to Table view
    await user.click(screen.getByRole("radio", { name: "Table" }));
    await waitFor(() => expect(screen.getByRole("table")).toBeTruthy());
    assertNoUnblurredLeaks("Overview table");
  });

  test("Top-level fleet, jobs, activity, and settings pages", async () => {
    const routes = [
      { path: "/jobs?screenshot=1", waitForText: "SYNTH_JOB_TITLE", structural: "Now" },
      {
        path: "/forks?screenshot=1",
        waitForText: "SYNTH_PROJ_AURORA",
        structural: "Waiting on you",
      },
      {
        path: "/standards?screenshot=1",
        waitForText: "SYNTH_PROJ_AURORA",
        structural: "Standards",
      },
      { path: "/services?screenshot=1", waitForText: "SYNTH_HOST_TITAN", structural: "Ports" },
      { path: "/runs?screenshot=1", waitForText: "SYNTH_RUN_NAME", structural: "Forge runs" },
      {
        path: "/activity?screenshot=1",
        waitForText: "SYNTH_NOTIF_TEXT",
        structural: "Notifications",
      },
    ];

    for (const route of routes) {
      const api = mockApi();
      const seed = setupSyntheticWorld(api);
      const { user } = renderApp(route.path);
      seed();
      await screen.findAllByText(route.waitForText);
      if (route.path.startsWith("/runs")) {
        await user.click(screen.getByRole("button", { name: /Step/ }));
        await screen.findAllByText(/SYNTH_LOG_SECRET/);
      }
      assertNoUnblurredLeaks(route.path);
      assertReadableStructuralText(route.structural);
      assertReadableStructuralText("Screenshot mode");
      cleanup();
      usePreferences.setState({ screenshotMode: false, screenshotSession: null });
      document.title = "";
    }
  });

  test("Settings sections (Discovery + FolderPicker, Screenshot mode, Backups + Restore dialog, Hidden projects, Gallery)", async () => {
    const api = mockApi();
    const seed = setupSyntheticWorld(api);
    const { user } = renderApp("/settings?screenshot=1");
    seed();
    await screen.findByRole("heading", { name: "Discovery" });
    await screen.findByDisplayValue("/SYNTH_DISCOVERY_ROOT");
    assertNoUnblurredLeaks("Settings Discovery");

    // Mount FolderPicker in screenshot mode via Browse button
    await user.click(screen.getAllByRole("button", { name: /Browse/ })[0] as HTMLElement);
    await screen.findAllByText("SYNTH_FOLDER_CHILD");
    assertNoUnblurredLeaks("Settings FolderPicker");
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    const nav = screen.getByRole("navigation", { name: "Settings sections" });
    for (const [section, waitText] of [
      ["Screenshot mode", "Blur identifying details"],
      ["Backups and reports", "SYNTH_BACKUP_NAME.sqlite3"],
      ["Hidden projects", "SYNTH_HIDDEN_PROJ"],
      ["Widget gallery", "SYNTH_GALLERY_NOTE"],
    ] as const) {
      await user.click(within(nav).getByRole("button", { name: section }));
      await screen.findAllByText(new RegExp(waitText));
      assertNoUnblurredLeaks(`Settings ${section}`);
      if (section === "Backups and reports") {
        // Exercise danger ActionButton dialog + Confirm.expected redaction in screenshot mode
        await user.click(screen.getByRole("button", { name: /Restore/ }));
        await screen.findByRole("dialog");
        assertNoUnblurredLeaks("Settings Backups Restore danger dialog");
        await user.keyboard("{Escape}");
        await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      }
    }
  });

  test("ProjectPage across all 12 tabs and missing-project state", async () => {
    const tabs: {
      tab: string;
      waitText: string | RegExp;
      interact?: (user: ReturnType<typeof renderApp>["user"]) => Promise<void>;
    }[] = [
      { tab: "launch", waitText: "SYNTH_SVC_LABEL" },
      {
        tab: "quality",
        waitText: "SYNTH_CHECK_LABEL",
        interact: async (user) => {
          await user.click(screen.getAllByText("SYNTH_CI_WORKFLOW")[0] as HTMLElement);
          await screen.findAllByText("SYNTH_STEP_NAME");
        },
      },
      {
        tab: "issues",
        waitText: "SYNTH_ISSUE_TITLE",
        interact: async (user) => {
          await user.click(screen.getByRole("button", { name: /Issue #11/ }));
          await screen.findAllByText("SYNTH_ISSUE_BODY");
        },
      },
      {
        tab: "git",
        waitText: "SYNTH_COMMIT_SUBJECT",
        interact: async (user) => {
          await user.click(screen.getByRole("button", { name: /Changed file/ }));
          await screen.findAllByText(/SYNTH_DIFF_LINE/);
        },
      },
      {
        tab: "fork",
        waitText: /SYNTH_UPSTREAM_BRANCH/,
        interact: async (user) => {
          await user.click(screen.getByRole("button", { name: /conflict/ }));
          await screen.findAllByText(/SYNTH_DIFF_LINE/);
        },
      },
      {
        tab: "standards",
        waitText: "SYNTH_FORGE_SUBJECT",
        interact: async (user) => {
          await user.click(screen.getByRole("button", { name: /Pinned hooks/ }));
          await screen.findAllByText("SYNTH_STD_DETAIL");
        },
      },
      { tab: "metrics", waitText: "SYNTH_METRIC_LABEL" },
      {
        tab: "actions",
        waitText: "SYNTH_ACTION_LABEL",
        interact: async (user) => {
          await user.click(screen.getAllByRole("button", { name: "Run" })[0] as HTMLElement);
          await screen.findByRole("dialog");
        },
      },
      {
        tab: "agents",
        waitText: "SYNTH_SESSION_PROMPT",
        interact: async (user) => {
          await user.click(screen.getByRole("button", { name: /delegate/ }));
          await screen.findAllByText("SYNTH_COMMENT_BODY");
        },
      },
      { tab: "activity", waitText: "SYNTH_ACTIVITY_TEXT" },
      { tab: "notes", waitText: "SYNTH_NOTE_SECRET" },
      {
        tab: "settings",
        waitText: "SYNTH_EDITOR_CMD",
        interact: async (user) => {
          await user.click(screen.getAllByRole("button", { name: "Edit" })[0] as HTMLElement);
          await screen.findByRole("dialog");
        },
      },
    ];

    for (const { tab, waitText, interact } of tabs) {
      const api = mockApi();
      const seed = setupSyntheticWorld(api);
      const { user } = renderApp(`/p/synth-aurora/${tab}?screenshot=1`);
      seed();
      await screen.findAllByText(waitText);
      assertNoUnblurredLeaks(`/p/synth-aurora/${tab}`);
      assertReadableStructuralText("Screenshot mode");
      if (interact) {
        await interact(user);
        assertNoUnblurredLeaks(`/p/synth-aurora/${tab} (interactive)`);
      }
      cleanup();
      usePreferences.setState({ screenshotMode: false, screenshotSession: null });
      document.title = "";
    }

    // Missing project state
    const api = mockApi();
    const seed = setupSyntheticWorld(api);
    renderApp("/p/synth-aurora-missing?screenshot=1");
    seed();
    await screen.findAllByText(/No project/);
    assertNoUnblurredLeaks("/p/synth-aurora-missing");
  });

  test("Command palette on a project page leaks no identifying strings in screenshot mode", async () => {
    const api = mockApi();
    const seed = setupSyntheticWorld(api);
    const { user } = renderApp("/p/synth-aurora?screenshot=1");
    seed();
    await screen.findAllByText("SYNTH_PROJ_AURORA");

    await user.keyboard("{Control>}k{/Control}");
    await screen.findByRole("dialog");
    assertNoUnblurredLeaks("CommandPalette open");
  });
});
