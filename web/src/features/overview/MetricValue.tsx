// A custom metric's latest value rendered by its manifest display kind.
import { Private, usePrivacy } from "@/components/Privacy";
import { StatusMark } from "@/components/status";
import { bytes, count, percent } from "@/lib/format";
import { duration } from "@/lib/time";
import type { Tone } from "@/schema/schema";

export interface MetricLike {
  display: "number" | "percent" | "duration" | "bytes" | "text" | "status";
  unit?: string | null;
  value?: boolean | number | string | null;
  status?: "ok" | "warn" | "fail" | null;
  error?: string | null;
}

const STATUS_TONE: Record<string, Tone> = { ok: "good", warn: "warn", fail: "bad" };

export function formatMetric(metric: MetricLike): string {
  const { value, display, unit } = metric;
  if (value === null || value === undefined) return "—";
  if (typeof value === "boolean") return value ? "yes" : "no";
  if (typeof value === "string") return value;
  const suffix = unit ? ` ${unit}` : "";
  switch (display) {
    case "percent":
      return percent(value, Math.abs(value) < 10 ? 1 : 0);
    case "duration":
      return duration(value);
    case "bytes":
      return bytes(value);
    case "number":
    case "status":
    case "text":
      return `${count(value)}${suffix}`;
  }
}

export function MetricValue({ metric }: { metric: MetricLike }) {
  const privacy = usePrivacy();
  if (metric.error) {
    return (
      <StatusMark tone="bad" title={privacy.attr("PinnedMetric.error", metric.error)}>
        error
      </StatusMark>
    );
  }
  const isStringValue = typeof metric.value === "string";
  const hasNumericUnit =
    typeof metric.value === "number" &&
    Boolean(metric.unit) &&
    (metric.display === "number" || metric.display === "status" || metric.display === "text");
  const content = isStringValue ? (
    <Private field="PinnedMetric.value">{formatMetric(metric)}</Private>
  ) : hasNumericUnit ? (
    <>
      {count(metric.value as number)} <Private field="PinnedMetric.unit">{metric.unit}</Private>
    </>
  ) : (
    formatMetric(metric)
  );
  if (metric.status) {
    const tone = STATUS_TONE[metric.status] ?? "neutral";
    return (
      <StatusMark tone={tone} strong={tone === "bad"} title={`status: ${metric.status}`}>
        <span className="figures">{content}</span>
      </StatusMark>
    );
  }
  return <span className="figures text-xs font-medium">{content}</span>;
}
