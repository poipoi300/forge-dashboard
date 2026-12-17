// forge's own evaluation runs: each project run as a trajectory of steps,
// with step outcome, duration, harness, and its captured output.
import { useState } from "react";
import { Link } from "wouter";
import { useAction } from "@/api/query";
import type { components } from "@/api/schema";
import { useServiceState } from "@/api/stream";
import { usePageTitle } from "@/app/title";
import { PathText, RelativeTime } from "@/components/data";
import { Private } from "@/components/Privacy";
import { EmptyState, QueryState, Section } from "@/components/states";
import { StatusMark } from "@/components/status";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { duration } from "@/lib/time";
import { cn } from "@/lib/utils";
import { ActionButton } from "@/schema/ActionButton";

type ForgeRun = components["schemas"]["ForgeRun"];
type StepSummary = components["schemas"]["StepSummary"];
type StepRef = components["schemas"]["StepRef"];

const EXIT_LABELS: Record<NonNullable<ForgeRun["exit_reason"]>, string> = {
  ok: "ok",
  timeout: "timed out",
  crash: "crashed",
  gate_fail: "gate failed",
  harness_error: "harness error",
};

function stepOutcome(step: StepSummary): string {
  if (step.skip_reason) return "skipped";
  if (step.exit_reason) return EXIT_LABELS[step.exit_reason];
  if (step.ok) return "ok";
  return step.timed_out ? "timed out" : `exit ${step.exit_code ?? "?"}`;
}

interface StepSelection {
  key: string;
  ref: StepRef;
  title: string;
}

function StepOutput({ step }: { step: StepSelection }) {
  const [which, setWhich] = useState<"stdout" | "stderr">("stdout");
  const output = useAction("/api/services/forge_runs/actions/step-output", {
    ...step.ref,
    which,
    offset: 0,
    limit: 2000,
  });
  return (
    <div className="flex flex-col gap-2">
      <div className="flex items-center justify-between gap-2">
        <span className="min-w-0 wrap-anywhere text-sm font-medium">
          <Private field="ForgeRun.name">{step.title}</Private>
        </span>
        <ToggleGroup
          type="single"
          size="sm"
          variant="outline"
          value={which}
          onValueChange={(value) => value && setWhich(value as "stdout" | "stderr")}
        >
          <ToggleGroupItem value="stdout" className="px-2 text-xs">
            stdout
          </ToggleGroupItem>
          <ToggleGroupItem value="stderr" className="px-2 text-xs">
            stderr
          </ToggleGroupItem>
        </ToggleGroup>
      </div>
      <QueryState query={output} rows={8}>
        {(data) => (
          <pre className="max-h-[32rem] overflow-auto rounded-md bg-board px-3 py-2 font-mono text-2xs whitespace-pre-wrap text-board-ink">
            {data.lines.length ? (
              <Private field="Log.line" block>
                {data.lines.join("\n")}
              </Private>
            ) : (
              `No ${which}.`
            )}
            {data.total_lines > data.lines.length
              ? `\n… ${data.total_lines - data.lines.length} more lines`
              : ""}
          </pre>
        )}
      </QueryState>
    </div>
  );
}

export function RunsPage() {
  usePageTitle("Forge runs");
  const state = useServiceState("forge_runs");
  const [selected, setSelected] = useState<StepSelection | null>(null);
  const runs = state?.runs ?? [];
  return (
    <div className="grid max-w-[100rem] grid-cols-[minmax(0,1fr)] gap-6 px-5 py-4 xl:grid-cols-[minmax(0,1.2fr)_minmax(0,1fr)]">
      <h1 className="sr-only">Forge runs</h1>
      <Section
        title="Forge runs"
        description={
          state?.notice ? (
            <Private field="ForgeRunsState.notice">{state.notice}</Private>
          ) : state?.roots.length ? (
            `${state.roots.filter((root) => root.exists).length} run roots`
          ) : undefined
        }
        actions={
          <ActionButton
            service="forge_runs"
            action="refresh"
            size="xs"
            variant="ghost"
            label="Re-read"
          />
        }
      >
        {runs.length ? (
          <ul className="flex flex-col gap-3">
            {runs.map((run) => {
              const passed = run.steps.filter((step) => step.ok).length;
              const attempted = run.steps.filter((step) => !step.skip_reason).length;
              const lastLegacyStep = run.run_id === null ? run.steps.at(-1) : undefined;
              const outcome = run.exit_reason
                ? EXIT_LABELS[run.exit_reason]
                : lastLegacyStep && stepOutcome(lastLegacyStep);
              const ok = run.exit_reason === "ok" || lastLegacyStep?.ok;
              return (
                <li
                  key={JSON.stringify([run.root, run.name, run.run_id])}
                  className="rounded-md border border-rule bg-surface"
                >
                  <header className="flex flex-wrap items-baseline justify-between gap-2 border-b border-rule px-3 py-1.5">
                    <div className="flex min-w-0 flex-col">
                      <span className="font-medium wrap-anywhere">
                        <Private field="ForgeRun.name">{run.name}</Private>
                      </span>
                      {run.run_id ? (
                        <code className="font-mono wrap-anywhere text-2xs text-ink-3">
                          <Private field="ForgeRun.run_id">{run.run_id}</Private>
                        </code>
                      ) : (
                        <span className="text-2xs text-ink-3">Legacy run</span>
                      )}
                    </div>
                    <span className="flex flex-wrap items-center gap-x-2 gap-y-1">
                      {outcome && <StatusMark tone={ok ? "good" : "bad"}>{outcome}</StatusMark>}
                      <span className="figures text-2xs text-ink-3">
                        {passed}/{attempted} steps ok
                        {run.total_duration_s !== null && ` · ${duration(run.total_duration_s)}`}
                        {run.last_activity !== null && (
                          <>
                            {" "}
                            · <RelativeTime at={run.last_activity} />
                          </>
                        )}
                      </span>
                    </span>
                  </header>
                  <ol className="flex flex-col">
                    {run.steps.map((step) => {
                      const ref: StepRef = {
                        root: run.root,
                        project: run.name,
                        run_id: run.run_id ?? undefined,
                        step: step.stem,
                      };
                      const key = JSON.stringify(ref);
                      const current = selected?.key === key;
                      return (
                        <li key={step.stem}>
                          <button
                            type="button"
                            disabled={step.skip_reason !== null}
                            onClick={() =>
                              setSelected({
                                key,
                                ref,
                                title: [run.name, run.run_id, step.name]
                                  .filter(Boolean)
                                  .join(" · "),
                              })
                            }
                            aria-current={current ? "true" : undefined}
                            className={cn(
                              "grid w-full grid-cols-[1.5rem_minmax(0,1fr)_6.5rem_4.5rem] items-center gap-2 px-3 py-1 text-left enabled:hover:bg-hover disabled:text-ink-3",
                              current && "bg-select",
                            )}
                          >
                            <span className="figures text-2xs text-ink-3">{step.index}</span>
                            <span className="min-w-0">
                              <span className="block truncate text-sm">
                                <Private field="StepSummary.name" fallback="Step">
                                  {step.name}
                                </Private>
                              </span>
                              <span className="block truncate text-2xs text-ink-3">
                                <Private field="StepSummary.harness">{step.harness}</Private>
                              </span>
                            </span>
                            <StatusMark
                              tone={step.skip_reason ? "neutral" : step.ok ? "good" : "bad"}
                              strong={!step.ok && !step.skip_reason}
                            >
                              {stepOutcome(step)}
                            </StatusMark>
                            <span className="figures text-right text-xs">
                              {step.duration_s === null ? "—" : duration(step.duration_s)}
                            </span>
                          </button>
                        </li>
                      );
                    })}
                  </ol>
                  {run.run_manifest_problem && (
                    <p className="border-t border-rule px-3 py-1 text-2xs text-amber-ink">
                      Run outcome could not be read.{" "}
                      <Private field="ForgeRun.run_manifest_problem">
                        {run.run_manifest_problem}
                      </Private>
                    </p>
                  )}
                  {run.unreadable.length ? (
                    <p className="border-t border-rule px-3 py-1 text-2xs text-amber-ink">
                      {run.unreadable.length} step records could not be read:{" "}
                      <Private field="UnreadableStep.problem">
                        {run.unreadable.map((item) => item.problem).join("; ")}
                      </Private>
                    </p>
                  ) : null}
                  <footer className="border-t border-rule px-3 py-1">
                    <PathText path={run.root} field="ForgeRun.root" />
                  </footer>
                </li>
              );
            })}
          </ul>
        ) : (
          <EmptyState title="No forge runs found">
            forge writes step-isolated runs under the roots in its forge.toml. Run roots:{" "}
            {state?.roots.length ? (
              <Private field="RunRoot.path">
                {state.roots.map((root) => root.path).join(", ")}
              </Private>
            ) : (
              "none known"
            )}
            .{" "}
            <Link href="/settings" className="text-info-ink hover:underline">
              Add a root
            </Link>
          </EmptyState>
        )}
      </Section>
      <div className="min-w-0 xl:sticky xl:top-14 xl:self-start">
        {selected ? (
          <StepOutput key={selected.key} step={selected} />
        ) : (
          <p className="pt-8 text-sm text-ink-3">Select a step for its output.</p>
        )}
      </div>
    </div>
  );
}
