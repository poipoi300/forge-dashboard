// One central fail-closed registry for screenshot mode.
//
// Every API field or UI text surface passes through `classifyField` /
// `isIdentifyingField`. Structural vocabularies, enums, numbers, booleans,
// statuses, and timings stay readable; every explicitly identifying or
// unregistered string field defaults to blurred so new backend fields are
// safe to publish by default.
import type { Schemas } from "@/api/client";
import { type JsonSchema, resolve } from "@/schema/schema";

type ApiFieldKey<M extends keyof Schemas = keyof Schemas> = M extends keyof Schemas
  ? Schemas[M] extends Record<string, unknown>
    ? `${M}.${Extract<keyof Schemas[M], string>}`
    : never
  : never;

/** Non-API UI surfaces that hold user- or machine-originated text. */
export type UiPrivacyField =
  | "Confirm.expected"
  | "Diff.content"
  | "Diff.path"
  | "Error.detail"
  | "Filter.tag"
  | "Group.root"
  | "Log.label"
  | "Log.line"
  | "Markdown.content"
  | "SavedView.name"
  | "Search.query"
  | "Toast.message"
  | "Transcript.content";

export type KnownPrivacyField = ApiFieldKey | UiPrivacyField | "Health.level";

export type PrivacyField = KnownPrivacyField | (string & {});

export type PrivacyClass = "public" | "identifying";

export interface ClassifyOptions {
  schema?: JsonSchema;
  root?: JsonSchema;
  value?: unknown;
}

/**
 * Exact canonical `ModelName.fieldName` keys whose string values are fixed
 * structural vocabularies, statuses, or safe categorical labels.
 *
 * Everything NOT in this allowlist (and not structurally constrained to a
 * number, boolean, or schema enum/const) defaults to `"identifying"`.
 */
export const PUBLIC_FIELDS: ReadonlySet<string> = new Set<KnownPrivacyField>([
  // Overview & ProjectSummary structural/categorical fields
  "ProjectSummary.role",
  "ProjectSummary.kind",
  "ProjectSummary.languages",
  "ProjectSummary.status",
  "ProjectSummary.favorite",
  "Health.level",
  "HealthReason.source",
  "HealthReason.level",
  "LastChange.source",
  "V1Progress.caption",
  "CheckFacts.result",
  "CheckFacts.stale",
  "CiFacts.conclusion",
  "CiFacts.open_pr_checks",
  "IssueFacts.github",
  "ForkFacts.last_sync",
  "StandardsFacts.drift",
  "AgentFacts.active",
  "ServiceBrief.state",
  "DeploymentBrief.environment",
  "DeploymentBrief.health",
  "PinnedMetric.display",
  "PinnedMetric.status",

  // Jobs, activity, and notifications
  "JobSummary.status",
  "JobSummary.kind",
  "ActivityEntry.service",
  "ActivityEntry.severity",
  "Notification.kind",
  "Notification.severity",

  // Services, deployments, and machine
  "ProjectServiceStatus.state",
  "DeploymentStatus.environment",
  "DeploymentStatus.health",

  // Forks
  "ForkRun.state",
  "ForkRun.strategy",
  "ForkStatus.source",

  // Standards, checks, CI, git, and GitHub
  "ComplianceCheck.result",
  "ComplianceCheck.fix",
  "ComplianceCheck.title",
  "CheckRunSummary.stage",
  "CheckRunSummary.outcome",
  "GitHubRun.outcome",
  "GitHubJob.outcome",
  "GitHubStep.outcome",
  "FileChange.kind",
  "GitHubIssue.state",
  "GitHubState.auth_source",
  "GitHubPull.checks",
  "CoverageReport.format",
  "Gate.stages",

  // Agents, branch runs, actions, metrics, forge runs, schedules
  "AgentProcess.provider",
  "AgentRunRecord.kind",
  "AgentRunRecord.outcome",
  "AgentRunRecord.provider",
  "AgentsState.harness_provider",
  "ClaudeSession.provider",
  "HarnessConfig.provider",
  "BranchRun.state",
  "BranchRun.kind",
  "BranchReview.status",
  "Artifact.kind",
  "ForgeRun.exit_reason",
  "StepSummary.exit_reason",
  "StepSummary.skip_reason",
  "IssueLifecycle.stage",
  "IssueProposal.disposition",
  "IssueProposal.severity",
  "IssueProposal.effort",
  "Metric.display",
  "LatestReading.display",
  "LatestReading.status",
  "CronSchedule.expression",

  // Widget gallery structural fields
  "GalleryState.status",
  "GalleryState.marker",
]);

/**
 * Explicit identifying overrides that take precedence over type/enum shortcuts.
 * Kept empty unless a non-string/enum field ever needs forced redaction.
 */
export const IDENTIFYING_OVERRIDES: ReadonlySet<string> = new Set<KnownPrivacyField>([]);

/** Strip array indices (`items[0].name` / `items[].name` -> `items.name`) without loose suffixing. */
export function normalizeFieldKey(field: string): string {
  return field.replace(/\[\d*\]/g, "");
}

/**
 * Canonical field key for a property of a schema object.
 * Prefers `parentSchema.title` (exact Pydantic model name) over a caller prefix.
 */
export function fieldKeyFor(
  parentSchema: JsonSchema | undefined,
  fieldName: string,
  fallbackPrefix?: string,
): string {
  const model = parentSchema?.title?.trim();
  if (model) return `${model}.${fieldName}`;
  return fallbackPrefix ? `${fallbackPrefix}.${fieldName}` : fieldName;
}

function isPrimitiveNonString(value: unknown): boolean {
  return (
    value === null || value === undefined || typeof value === "number" || typeof value === "boolean"
  );
}

/**
 * Classify a field as `"public"` (stays readable) or `"identifying"` (blurred in screenshot mode).
 *
 * Fail-closed: any unregistered string field defaults to `"identifying"`.
 */
export function classifyField(field: PrivacyField, options: ClassifyOptions = {}): PrivacyClass {
  const key = normalizeFieldKey(field);
  if (IDENTIFYING_OVERRIDES.has(key)) return "identifying";
  if (PUBLIC_FIELDS.has(key)) return "public";

  if (options.schema) {
    const { schema } = resolve(options.schema, options.root ?? options.schema);
    if (schema.enum || schema.const !== undefined) return "public";
    const types = (
      Array.isArray(schema.type) ? schema.type : schema.type ? [schema.type] : []
    ).filter((item) => item !== "null");
    if (
      types.length > 0 &&
      types.every((item) => item === "boolean" || item === "integer" || item === "number")
    ) {
      // Guard against non-numeric strings passed to numeric/duration/bytes fields.
      if (!("value" in options) || isPrimitiveNonString(options.value)) return "public";
    }
  }

  if ("value" in options && isPrimitiveNonString(options.value)) return "public";

  return "identifying";
}

export function isIdentifyingField(field: PrivacyField, options: ClassifyOptions = {}): boolean {
  return classifyField(field, options) === "identifying";
}
