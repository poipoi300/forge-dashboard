// Shared rendering primitives for screenshot mode, backed by the single
// central privacy registry in `@/lib/privacy`.
//
// When screenshot mode is off or the field is registered public, `<Private>`
// renders `children` directly with zero wrapper DOM nodes. When active on an
// identifying field, it keeps layout and text metrics intact while blurring
// visually (`data-blurred="true"`) and hiding the raw text from assistive
// technology (`aria-hidden="true"`), with an optional generic `fallback` for
// interactive controls that need a non-identifying accessible name.
import type { ReactNode } from "react";
import { useScreenshotActive } from "@/app/preferences";
import { type ClassifyOptions, isIdentifyingField, type PrivacyField } from "@/lib/privacy";
import { cn } from "@/lib/utils";
import type { JsonSchema } from "@/schema/schema";

export interface PrivateProps {
  field: PrivacyField;
  schema?: JsonSchema;
  root?: JsonSchema;
  value?: unknown;
  /** Render a block-level wrapper (`<div>`) instead of inline (`<span>`) for block children. */
  block?: boolean;
  /** Generic non-identifying accessible name when placed inside a link or button. */
  fallback?: string;
  className?: string;
  children: ReactNode;
}

export function Private({
  field,
  schema,
  root,
  value,
  block = false,
  fallback,
  className,
  children,
}: PrivateProps) {
  const active = useScreenshotActive();
  const options: ClassifyOptions = {
    ...(schema !== undefined ? { schema } : {}),
    ...(root !== undefined ? { root } : {}),
    ...(value !== undefined ? { value } : {}),
  };
  if (!active || !isIdentifyingField(field, options)) return <>{children}</>;
  const Tag = block ? "div" : "span";
  return (
    <>
      <Tag
        data-blurred="true"
        data-privacy-field={field}
        aria-hidden="true"
        className={cn("screenshot-blur", className)}
      >
        {children}
      </Tag>
      {fallback ? <span className="sr-only">{fallback}</span> : null}
    </>
  );
}

export interface PrivacyHelpers {
  active: boolean;
  isIdentifying: (field: PrivacyField, options?: ClassifyOptions) => boolean;
  /** Redact a native attribute (`title`, `aria-label`, `placeholder`) when identifying. */
  attr: <T extends string | undefined>(
    field: PrivacyField,
    value: T,
    fallback?: string,
    options?: ClassifyOptions,
  ) => string | undefined;
  /** Swap a composite accessible label when identifying. */
  label: (field: PrivacyField, full: string, redacted: string, options?: ClassifyOptions) => string;
  /** Omit an identifying external `href` while screenshot mode is active. */
  href: (
    field: PrivacyField,
    url: string | undefined,
    options?: ClassifyOptions,
  ) => string | undefined;
  /** Props for `<input>` / `<textarea>` holding a non-empty identifying value. */
  inputProps: (
    field: PrivacyField,
    value: string,
    baseClassName?: string,
    options?: ClassifyOptions,
  ) => {
    className?: string;
    "data-blurred"?: "true";
    "data-privacy-field"?: string;
  };
}

export function usePrivacy(): PrivacyHelpers {
  const active = useScreenshotActive();

  const isIdentifying = (field: PrivacyField, options?: ClassifyOptions): boolean =>
    active && isIdentifyingField(field, options);

  const attr = <T extends string | undefined>(
    field: PrivacyField,
    value: T,
    fallback?: string,
    options?: ClassifyOptions,
  ): string | undefined => (isIdentifying(field, options) ? fallback : value);

  const label = (
    field: PrivacyField,
    full: string,
    redacted: string,
    options?: ClassifyOptions,
  ): string => (isIdentifying(field, options) ? redacted : full);

  const href = (
    field: PrivacyField,
    url: string | undefined,
    options?: ClassifyOptions,
  ): string | undefined => (isIdentifying(field, options) ? undefined : url);

  const inputProps = (
    field: PrivacyField,
    value: string,
    baseClassName?: string,
    options?: ClassifyOptions,
  ) => {
    if (!value || !isIdentifying(field, options)) return { className: baseClassName };
    return {
      "data-blurred": "true" as const,
      "data-privacy-field": field,
      className: cn(baseClassName, "screenshot-blur-input"),
    };
  };

  return { active, isIdentifying, attr, label, href, inputProps };
}
