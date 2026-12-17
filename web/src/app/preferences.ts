// Viewer preferences kept in the browser: theme, density, overview view,
// screenshot mode. Favourites' order lives on the server; these do not.
import { useCallback, useEffect } from "react";
import { useLocation, useSearch } from "wouter";
import { create } from "zustand";
import { persist } from "zustand/middleware";

export type ThemeChoice = "system" | "light" | "dark";
export type Density = "comfortable" | "compact";
export type OverviewMode = "grid" | "table";

export interface SavedView {
  name: string;
  query: string;
}

interface Preferences {
  theme: ThemeChoice;
  density: Density;
  overview: OverviewMode;
  savedViews: SavedView[];
  tableColumns: string[] | null;
  screenshotMode: boolean;
  /** Session-only override for `?screenshot=1` (never persisted to localStorage). */
  screenshotSession: boolean | null;
  setTheme: (theme: ThemeChoice) => void;
  setDensity: (density: Density) => void;
  setOverview: (mode: OverviewMode) => void;
  saveView: (view: SavedView) => void;
  deleteView: (name: string) => void;
  setTableColumns: (columns: string[] | null) => void;
  setScreenshotMode: (on: boolean) => void;
  setScreenshotSession: (on: boolean | null) => void;
}

export const usePreferences = create<Preferences>()(
  persist(
    (set) => ({
      theme: "system",
      density: "comfortable",
      overview: "grid",
      savedViews: [],
      tableColumns: null,
      screenshotMode: false,
      screenshotSession: null,
      setTheme: (theme) => set({ theme }),
      setDensity: (density) => set({ density }),
      setOverview: (overview) => set({ overview }),
      saveView: (view) =>
        set((state) => ({
          savedViews: [...state.savedViews.filter((item) => item.name !== view.name), view],
        })),
      deleteView: (name) =>
        set((state) => ({ savedViews: state.savedViews.filter((item) => item.name !== name) })),
      setTableColumns: (tableColumns) => set({ tableColumns }),
      setScreenshotMode: (screenshotMode) => set({ screenshotMode }),
      setScreenshotSession: (screenshotSession) => set({ screenshotSession }),
    }),
    {
      name: "forge-dashboard-preferences",
      partialize: (state) => ({
        theme: state.theme,
        density: state.density,
        overview: state.overview,
        savedViews: state.savedViews,
        tableColumns: state.tableColumns,
        screenshotMode: state.screenshotMode,
      }),
    },
  ),
);

/** Whether a URL query string asks for screenshot mode (`?screenshot=1`). */
export function isScreenshotUrlFlag(search: string): boolean {
  return new URLSearchParams(search).get("screenshot") === "1";
}

/** Remove `screenshot` from a query string while keeping every other parameter. */
export function stripScreenshotParam(search: string): string {
  const params = new URLSearchParams(search);
  params.delete("screenshot");
  const text = params.toString();
  return text ? `?${text}` : "";
}

/**
 * Lightweight read-only check for `<Private>` and `usePrivacy()` leaves.
 * Avoids mounting `useLocation`, effects, or callbacks on every leaf node.
 */
export function useScreenshotActive(): boolean {
  const search = useSearch();
  const persisted = usePreferences((preferences) => preferences.screenshotMode);
  const session = usePreferences((preferences) => preferences.screenshotSession);
  const urlFlag = isScreenshotUrlFlag(search);
  return session !== null ? session : urlFlag ? true : persisted;
}

/**
 * Active screenshot-mode state and setter.
 *
 * `?screenshot=1` activates screenshot mode synchronously on first render and
 * latches for the browser session without modifying persisted preferences, so
 * automated captures stay isolated from normal browsing. Toggling off clears
 * both the persisted preference and any `?screenshot=1` URL flag.
 */
export function useScreenshotMode(): {
  active: boolean;
  fromUrl: boolean;
  setActive: (next: boolean) => void;
  toggle: () => void;
} {
  const search = useSearch();
  const [location, navigate] = useLocation();
  const persisted = usePreferences((preferences) => preferences.screenshotMode);
  const session = usePreferences((preferences) => preferences.screenshotSession);
  const setPersisted = usePreferences((preferences) => preferences.setScreenshotMode);
  const setSession = usePreferences((preferences) => preferences.setScreenshotSession);

  const urlFlag = isScreenshotUrlFlag(search);
  const active = session !== null ? session : urlFlag ? true : persisted;
  const fromUrl = session === true || (session === null && urlFlag);

  useEffect(() => {
    if (urlFlag && session === null) setSession(true);
    else if (!urlFlag && session === false) setSession(null);
  }, [urlFlag, session, setSession]);

  const setActive = useCallback(
    (next: boolean) => {
      if (next) {
        setSession(null);
        setPersisted(true);
        return;
      }
      setPersisted(false);
      if (urlFlag) {
        setSession(false);
        navigate(`${location}${stripScreenshotParam(search)}`, { replace: true });
      } else {
        setSession(null);
      }
    },
    [location, navigate, search, setPersisted, setSession, urlFlag],
  );

  const toggle = useCallback(() => setActive(!active), [active, setActive]);

  return { active, fromUrl, setActive, toggle };
}

/** Keep `data-screenshot="on"` on `<html>` while screenshot mode is active. */
export function useScreenshotModeSync(): void {
  const { active } = useScreenshotMode();
  useEffect(() => {
    if (active) document.documentElement.dataset.screenshot = "on";
    else delete document.documentElement.dataset.screenshot;
    return () => {
      delete document.documentElement.dataset.screenshot;
    };
  }, [active]);
}

export function resolvedTheme(choice: ThemeChoice, prefersDark: boolean): "light" | "dark" {
  if (choice === "system") return prefersDark ? "dark" : "light";
  return choice;
}

/** Keep `data-theme` and `data-density` on <html> in step with the preferences and the OS. */
export function applyPreferences(): () => void {
  const media = window.matchMedia("(prefers-color-scheme: dark)");
  const apply = () => {
    const { theme, density } = usePreferences.getState();
    document.documentElement.dataset.theme = resolvedTheme(theme, media.matches);
    document.documentElement.dataset.density = density;
  };
  apply();
  media.addEventListener("change", apply);
  const unsubscribe = usePreferences.subscribe(apply);
  return () => {
    media.removeEventListener("change", apply);
    unsubscribe();
  };
}
