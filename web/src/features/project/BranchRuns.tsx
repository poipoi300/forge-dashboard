// Agent work that lands on a branch (standards bring-up, adopt, delegated
// issues, dependency updates): what it changed, how the checks went, and
// the merge / open PR / discard decision, which stays with the maintainer.
import { GitMerge, GitPullRequest, MessageSquare, Trash2 } from "lucide-react";
import { useState } from "react";
import type { Schemas } from "@/api/client";
import { useAction } from "@/api/query";
import { DiffView } from "@/components/DiffView";
import { RelativeTime } from "@/components/data";
import { Private, usePrivacy } from "@/components/Privacy";
import { QueryState } from "@/components/states";
import { StatusMark } from "@/components/status";
import { Button } from "@/components/ui/button";
import { ActionButton } from "@/schema/ActionButton";
import type { Tone } from "@/schema/schema";

type BranchRun = Schemas["BranchRun"];

const STATE_TONE: Record<string, Tone> = {
  running: "info",
  ready: "info",
  merged: "good",
  "pr-opened": "good",
  discarded: "neutral",
  failed: "bad",
};

const REVIEW_LABEL = {
  running: "Review running",
  completed: "Review complete",
  stale: "Review stale",
  failed: "Review unavailable",
} as const;

const REVIEW_TONE: Record<keyof typeof REVIEW_LABEL, Tone> = {
  running: "info",
  completed: "neutral",
  stale: "warn",
  failed: "bad",
};

function BranchDiff({ runId }: { runId: number }) {
  const diff = useAction(
    "/api/services/agents/actions/branch-diff",
    { run_id: runId },
    { follow: ["agents"] },
  );
  return (
    <QueryState query={diff}>
      {(data) => <DiffView diff={data.diff} empty="The branch has no changes." />}
    </QueryState>
  );
}

function RunCard({ run }: { run: BranchRun }) {
  const [showDiff, setShowDiff] = useState(false);
  const privacy = usePrivacy();
  const context = { projectId: run.project_id };
  const tone = STATE_TONE[run.state] ?? "neutral";
  const safePrUrl = run.pr_url ? privacy.href("BranchRun.pr_url", run.pr_url) : undefined;
  return (
    <li className="flex flex-col gap-2 px-3 py-2.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="flex min-w-0 items-center gap-2">
          <StatusMark tone={tone} strong={tone === "bad"}>
            {run.state}
          </StatusMark>
          <span className="truncate text-sm font-medium">
            <Private field="BranchRun.title">{run.title}</Private>
          </span>
        </span>
        <span className="text-2xs text-ink-3">
          {run.kind} · <RelativeTime at={run.updated_at} />
        </span>
      </div>
      <p className="font-mono text-2xs text-ink-3">
        <Private field="BranchRun.branch">{run.branch}</Private> from{" "}
        <Private field="BranchRun.base_branch">{run.base_branch}</Private>@
        <Private field="BranchRun.base_sha">{run.base_sha.slice(0, 8)}</Private> ·{" "}
        {run.files_changed} files
        {run.agent_attempts ? ` · agent ×${run.agent_attempts}` : ""}
      </p>
      {run.compliance_before && run.compliance_after ? (
        <p className="figures text-xs">
          standards {run.compliance_before.passing}/{run.compliance_before.total} →{" "}
          <span className="font-semibold">
            {run.compliance_after.passing}/{run.compliance_after.total}
          </span>
          {run.still_failing.length ? (
            <span className="text-amber-ink">
              {" "}
              · still failing:{" "}
              <Private field="BranchRun.still_failing">{run.still_failing.join(", ")}</Private>
            </span>
          ) : null}
        </p>
      ) : null}
      {run.summary ? (
        <p className="text-xs text-ink-2">
          <Private field="BranchRun.summary">{run.summary}</Private>
        </p>
      ) : null}
      {run.error ? (
        <p className="text-xs text-signal-ink">
          <Private field="BranchRun.error">{run.error}</Private>
        </p>
      ) : null}
      {run.checks.length ? (
        <div className="flex flex-wrap gap-2">
          {run.checks.map((check) => (
            <StatusMark
              key={check.check_id}
              tone={
                check.outcome === "passed" ? "good" : check.outcome === "never" ? "neutral" : "bad"
              }
            >
              <Private field="CheckOutcomeBrief.label">{check.label}</Private>
            </StatusMark>
          ))}
        </div>
      ) : null}
      {run.review ? (
        <div className="space-y-1 rounded-sm border border-rule px-2 py-1.5">
          <div className="flex flex-wrap items-center gap-2">
            <StatusMark tone={REVIEW_TONE[run.review.status]}>
              {REVIEW_LABEL[run.review.status]}
            </StatusMark>
            <code
              className="text-2xs text-ink-3"
              title={privacy.attr(
                "BranchReview.head_sha",
                `${run.review.base_sha} → ${run.review.head_sha}`,
              )}
            >
              <Private field="BranchReview.base_sha">{run.review.base_sha.slice(0, 8)}</Private> →{" "}
              <Private field="BranchReview.head_sha">{run.review.head_sha.slice(0, 8)}</Private>
            </code>
          </div>
          {run.review.verdict ? (
            <p className="whitespace-pre-wrap break-words text-xs text-ink-2">
              <Private field="BranchReview.verdict">{run.review.verdict}</Private>
            </p>
          ) : null}
          {run.review.error ? (
            <p className="text-xs text-signal-ink">
              <Private field="BranchReview.error">{run.review.error}</Private>
            </p>
          ) : null}
        </div>
      ) : null}
      <div className="flex flex-wrap gap-1.5">
        {(run.state === "ready" || run.state === "pr-opened") &&
        run.agent_run_ids.length > 0 &&
        run.review?.status !== "running" ? (
          <ActionButton
            service="agents"
            action="review-branch"
            context={context}
            input={{ run_id: run.id }}
            size="xs"
            icon={<MessageSquare />}
          />
        ) : null}
        {run.state === "ready" ? (
          <>
            <ActionButton
              service="agents"
              action="merge-branch"
              context={context}
              input={{ run_id: run.id }}
              size="xs"
              variant="default"
              icon={<GitMerge />}
              label="Merge"
            />
            <ActionButton
              service="agents"
              action="open-pr"
              context={context}
              input={{ run_id: run.id }}
              size="xs"
              icon={<GitPullRequest />}
              label="Open PR…"
            />
            <ActionButton
              service="agents"
              action="discard-branch"
              context={context}
              input={{ run_id: run.id }}
              size="xs"
              variant="ghost"
              icon={<Trash2 />}
              label="Discard"
              confirmText={run.branch}
            />
          </>
        ) : null}
        {run.pr_url ? (
          <Button asChild variant="link" size="xs">
            <a
              href={safePrUrl}
              target={safePrUrl ? "_blank" : undefined}
              rel={safePrUrl ? "noreferrer" : undefined}
            >
              Pull request
            </a>
          </Button>
        ) : null}
        <Button
          variant="ghost"
          size="xs"
          onClick={() => setShowDiff((value) => !value)}
          aria-expanded={showDiff}
        >
          {showDiff ? "Hide diff" : "Show diff"}
        </Button>
      </div>
      {showDiff ? <BranchDiff runId={run.id} /> : null}
    </li>
  );
}

export function BranchRuns({
  projectId,
  kinds,
  empty,
}: {
  projectId: string;
  kinds: string[];
  empty: string;
}) {
  const runs = useAction(
    "/api/services/agents/actions/branch-runs",
    { project_id: projectId, kind: null },
    { follow: ["agents", "git"] },
  );
  return (
    <QueryState query={runs}>
      {(data) => {
        const shown = data.runs.filter((run) => kinds.includes(run.kind));
        return shown.length ? (
          <ul className="flex flex-col divide-y divide-rule rounded-md border border-rule bg-surface">
            {shown.map((run) => (
              <RunCard key={run.id} run={run} />
            ))}
          </ul>
        ) : (
          <p className="text-sm text-ink-3">{empty}</p>
        );
      }}
    </QueryState>
  );
}
