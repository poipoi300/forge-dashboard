// The browser tab names the page, so a row of dashboard tabs stays tellable apart.
import { useEffect } from "react";
import { usePrivacy } from "@/components/Privacy";
import type { PrivacyField } from "@/lib/privacy";

export const APP_TITLE = "forge dashboard";

export function usePageTitle(
  title: string | null,
  options?: { field?: PrivacyField; fallback?: string },
): void {
  const privacy = usePrivacy();
  const visible =
    title && options?.field && privacy.isIdentifying(options.field)
      ? (options.fallback ?? null)
      : title;
  useEffect(() => {
    document.title = visible ? `${visible} · ${APP_TITLE}` : APP_TITLE;
  }, [visible]);
}
