import { describe, expect, test } from "bun:test";
import { act, cleanup, screen, waitFor, within } from "@testing-library/react";
import { isScreenshotUrlFlag, stripScreenshotParam, usePreferences } from "@/app/preferences";
import { Private, usePrivacy } from "@/components/Privacy";
import { classifyField, fieldKeyFor, isIdentifyingField, normalizeFieldKey } from "@/lib/privacy";
import { SchemaView } from "@/schema/SchemaView";
import type { JsonSchema } from "@/schema/schema";
import { makeProject, makeProjectsState } from "./factories";
import { installHarness, mockApi, renderApp, renderWithProviders, seedStream } from "./harness";
import { DISCOVERY_CONFIG, routeConfig } from "./settings-support";

installHarness();

function Probe({ value }: { value: string }) {
  const privacy = usePrivacy();
  return (
    <div>
      <Private field="ProjectSummary.name" fallback="Project name">
        <span>SYNTH_INLINE</span>
      </Private>
      <Private field="ProjectSummary.summary" block>
        SYNTH_BLOCK
      </Private>
      <Private field="ProjectSummary.status">active</Private>
      <a
        href={privacy.href("ProjectLinks.github", "https://synth.invalid/repo")}
        title={privacy.attr("ProjectSummary.name", "SYNTH_TITLE", "Hidden")}
        aria-label={privacy.label("ProjectSummary.name", "Open SYNTH_NAME", "Open project")}
      >
        Open repository
      </a>
      <input
        aria-label="probe-input"
        defaultValue={value}
        {...privacy.inputProps("Search.query", value, "base-cls")}
      />
    </div>
  );
}

describe("privacy registry classification", () => {
  test("blurs known identifying fields across models", () => {
    const identifying = [
      "ProjectSummary.name",
      "ProjectSummary.id",
      "ProjectSummary.summary",
      "ProjectSummary.path",
      "ProjectSummary.machine",
      "ProjectSummary.tags",
      "ProjectSummary.status_note",
      "GitFacts.branch",
      "JobSummary.title",
      "MachineState.hostname",
      "MachineState.operating_system",
      "GitHubIssue.author",
      "Notification.title",
      "PinnedMetric.unit",
      "ForkStatus.upstream_url",
      "ClaudeSession.first_prompt",
    ];
    for (const field of identifying) {
      expect(classifyField(field)).toBe("identifying");
      expect(isIdentifyingField(field)).toBe(true);
    }
  });

  test("keeps registered structural vocabularies, statuses, and counts readable", () => {
    const publicFields = [
      "ProjectSummary.status",
      "ProjectSummary.role",
      "ProjectSummary.kind",
      "ProjectSummary.languages",
      "Health.level",
      "V1Progress.caption",
      "CheckFacts.result",
      "JobSummary.status",
      "JobSummary.kind",
      "ComplianceCheck.result",
      "ComplianceCheck.title",
      "ActivityEntry.service",
      "Notification.kind",
      "CronSchedule.expression",
    ];
    for (const field of publicFields) {
      expect(classifyField(field)).toBe("public");
      expect(isIdentifyingField(field)).toBe(false);
    }
  });

  test("defaults any unregistered API string field to blurred", () => {
    expect(isIdentifyingField("ProjectSummary.brand_new_field")).toBe(true);
    expect(isIdentifyingField("FutureService.owner_handle", { schema: { type: "string" } })).toBe(
      true,
    );
    // Non-enum badges and chips are presentation hints, not safe vocabularies.
    expect(
      isIdentifyingField("ProjectSummary.custom_badge", {
        schema: { type: "string", "x-ui": { format: "badge" } },
      }),
    ).toBe(true);
    expect(
      isIdentifyingField("ProjectSummary.custom_chip", {
        schema: { type: "string", "x-ui": { format: "chip" } },
      }),
    ).toBe(true);
    // No loose suffix matching against allowlisted leaf names.
    expect(isIdentifyingField("UnknownModel.title")).toBe(true);
    expect(isIdentifyingField("UnknownModel.source")).toBe(true);
    expect(isIdentifyingField("UnknownModel.result")).toBe(true);
    expect(isIdentifyingField("UnknownModel.status")).toBe(true);
    // Non-numeric strings passed to numeric formats still fail closed.
    expect(
      isIdentifyingField("UnknownModel.elapsed", {
        schema: { type: "number", "x-ui": { format: "duration" } },
        value: "custom-label",
      }),
    ).toBe(true);
    // Multi-type schemas including string fail closed even without a runtime value.
    expect(
      isIdentifyingField("UnknownModel.mixed", {
        schema: { type: ["integer", "string"] },
      }),
    ).toBe(true);
    expect(
      isIdentifyingField("UnknownModel.nullable_count", {
        schema: { type: ["integer", "null"] },
      }),
    ).toBe(false);
  });

  test("keeps unregistered enums, booleans, numbers, and normalized array keys accurate", () => {
    expect(
      isIdentifyingField("FutureModel.mode", {
        schema: { type: "string", enum: ["fast", "safe"] },
      }),
    ).toBe(false);
    expect(isIdentifyingField("FutureModel.tag", { schema: { const: "v1" } })).toBe(false);
    expect(isIdentifyingField("FutureModel.count", { schema: { type: "integer" } })).toBe(false);
    expect(isIdentifyingField("FutureModel.enabled", { schema: { type: "boolean" } })).toBe(false);
    expect(isIdentifyingField("FutureModel.ratio", { value: 42 })).toBe(false);
    expect(isIdentifyingField("FutureModel.missing", { value: null })).toBe(false);
    expect(normalizeFieldKey("ProjectSummary.languages[0]")).toBe("ProjectSummary.languages");
    expect(isIdentifyingField("ProjectSummary.languages[0]")).toBe(false);
    expect(fieldKeyFor({ title: "ProjectSummary" }, "name")).toBe("ProjectSummary.name");
    expect(fieldKeyFor({}, "custom", "CustomRoot")).toBe("CustomRoot.custom");
  });

  test("SchemaView automatically blurs unregistered API string fields, maps, and non-enum badges", () => {
    usePreferences.setState({ screenshotMode: true });
    const schema: JsonSchema = {
      title: "FutureState",
      type: "object",
      properties: {
        unregistered_text: { type: "string" },
        unregistered_badge: { type: "string", "x-ui": { format: "badge" } },
        unregistered_list: { type: "array", items: { type: "string" } },
        unregistered_map: { type: "object", additionalProperties: { type: "string" } },
        unregistered_enum: { type: "string", enum: ["ready", "idle"] },
        unregistered_count: { type: "integer" },
      },
    };
    renderWithProviders(
      <SchemaView
        schema={schema}
        root={schema}
        value={{
          unregistered_text: "SYNTH_UNREG_TEXT",
          unregistered_badge: "SYNTH_UNREG_BADGE",
          unregistered_list: ["SYNTH_UNREG_ITEM"],
          unregistered_map: { SYNTH_MAP_KEY: "SYNTH_MAP_VAL" },
          unregistered_enum: "ready",
          unregistered_count: 99,
        }}
      />,
    );

    for (const secret of [
      "SYNTH_UNREG_TEXT",
      "SYNTH_UNREG_BADGE",
      "SYNTH_UNREG_ITEM",
      "SYNTH_MAP_KEY",
      "SYNTH_MAP_VAL",
    ]) {
      const node = screen.getByText(new RegExp(secret));
      const blurred = node.closest('[data-blurred="true"]');
      expect(blurred).not.toBeNull();
      expect(blurred?.getAttribute("aria-hidden")).toBe("true");
    }

    const enumNode = screen.getByText("ready");
    expect(enumNode.closest('[data-blurred="true"]')).toBeNull();
    const countNode = screen.getByText("99");
    expect(countNode.closest('[data-blurred="true"]')).toBeNull();
    expect(document.body.querySelectorAll('[data-blurred="true"]').length).toBeGreaterThanOrEqual(
      5,
    );
  });

  test("Private and usePrivacy helpers enforce zero-DOM-change when off and redact when on", () => {
    // Off: zero blur wrappers and original attributes.
    usePreferences.setState({ screenshotMode: false, screenshotSession: null });
    renderWithProviders(<Probe value="SYNTH_QUERY" />);
    expect(document.querySelector('[data-blurred="true"]')).toBeNull();
    const linkOff = screen.getByRole("link", { name: "Open SYNTH_NAME" });
    expect(linkOff.getAttribute("href")).toBe("https://synth.invalid/repo");
    expect(linkOff.getAttribute("title")).toBe("SYNTH_TITLE");
    expect(screen.getByLabelText("probe-input").className).toBe("base-cls");

    // On: identifying text blurred, public status untouched, input blurred only when non-empty.
    act(() => usePreferences.setState({ screenshotMode: true }));
    expect(screen.getByText("SYNTH_INLINE").closest('[data-blurred="true"]')?.tagName).toBe("SPAN");
    expect(screen.getByText("Project name").className).toContain("sr-only");
    expect(screen.getByText("SYNTH_BLOCK").closest('[data-blurred="true"]')?.tagName).toBe("DIV");
    expect(screen.getByText("active").closest('[data-blurred="true"]')).toBeNull();
    const linkOn = screen.getByLabelText("Open project");
    expect(linkOn.getAttribute("href")).toBeNull();
    expect(linkOn.getAttribute("title")).toBe("Hidden");
    const inputFilled = screen.getByLabelText("probe-input");
    expect(inputFilled.getAttribute("data-blurred")).toBe("true");
    expect(inputFilled.className).toContain("screenshot-blur-input");

    cleanup();
    renderWithProviders(<Probe value="" />);
    expect(screen.getByLabelText("probe-input").getAttribute("data-blurred")).toBeNull();
  });

  test("SchemaView blurs unregistered fields inside anyOf unions and object arrays", () => {
    usePreferences.setState({ screenshotMode: true });
    const schema: JsonSchema = {
      title: "UnionState",
      type: "object",
      properties: {
        variant: {
          anyOf: [{ type: "string" }, { type: "null" }],
        },
        rows: {
          type: "array",
          items: {
            title: "FutureRow",
            type: "object",
            properties: {
              secret_label: { type: "string" },
              count: { type: "integer" },
            },
          },
        },
      },
    };
    renderWithProviders(
      <SchemaView
        schema={schema}
        root={schema}
        value={{
          variant: "SYNTH_UNION_SECRET",
          rows: [{ secret_label: "SYNTH_ROW_SECRET", count: 7 }],
        }}
      />,
    );
    expect(screen.getByText("SYNTH_UNION_SECRET").closest('[data-blurred="true"]')).not.toBeNull();
    expect(screen.getByText("SYNTH_ROW_SECRET").closest('[data-blurred="true"]')).not.toBeNull();
    expect(screen.getByText("7").closest('[data-blurred="true"]')).toBeNull();
  });
});

describe("screenshot mode URL flag, controls, and badge", () => {
  test("parses and strips ?screenshot=1 without disturbing other params", () => {
    expect(isScreenshotUrlFlag("?screenshot=1")).toBe(true);
    expect(isScreenshotUrlFlag("?health=failing&screenshot=1")).toBe(true);
    expect(isScreenshotUrlFlag("?screenshot=0")).toBe(false);
    expect(stripScreenshotParam("?health=failing&screenshot=1")).toBe("?health=failing");
    expect(stripScreenshotParam("?screenshot=1")).toBe("");
  });

  test("?screenshot=1 activates immediately without persisting to localStorage and survives navigation", async () => {
    mockApi().config("discovery", { ...DISCOVERY_CONFIG });
    const { user, location } = renderApp("/?screenshot=1");
    seedStream({
      projects: makeProjectsState([makeProject("synth-a", { name: "SYNTH_PROJ_ALPHA" })]),
    });

    expect(document.documentElement.dataset.screenshot).toBe("on");
    expect(
      screen.getAllByRole("button", { name: /Screenshot mode active/ }).length,
    ).toBeGreaterThan(0);
    expect(usePreferences.getState().screenshotMode).toBe(false);
    const stored = JSON.parse(localStorage.getItem("forge-dashboard-preferences") ?? "null");
    expect(stored?.state?.screenshotMode ?? false).toBe(false);

    // Navigating via the rail keeps screenshot mode active for the session.
    const nav = screen.getByRole("navigation", { name: "Sections" });
    await user.click(within(nav).getByRole("link", { name: /^Jobs/ }));
    expect(location()).toBe("/jobs");
    expect(document.documentElement.dataset.screenshot).toBe("on");
    expect(
      screen.getAllByRole("button", { name: /Screenshot mode active/ }).length,
    ).toBeGreaterThan(0);
  });

  test("clicking the visible badge turns screenshot mode off, strips ?screenshot=1, and allows re-entering ?screenshot=1", async () => {
    mockApi().config("discovery", { ...DISCOVERY_CONFIG });
    const { user, location, navigate } = renderApp("/?health=failing&screenshot=1");
    seedStream({ projects: makeProjectsState([makeProject("a")]) });

    expect(document.documentElement.dataset.screenshot).toBe("on");
    const badge = screen.getAllByRole("button", { name: /Screenshot mode active/ })[0];
    if (!badge) throw new Error("missing screenshot badge");
    await user.click(badge);

    await waitFor(() => {
      expect("screenshot" in document.documentElement.dataset).toBe(false);
    });
    expect(screen.queryByRole("button", { name: /Screenshot mode active/ })).toBeNull();
    expect(location()).toBe("/?health=failing");
    await waitFor(() => {
      expect(usePreferences.getState().screenshotSession).toBeNull();
    });

    // Re-entering a ?screenshot=1 URL later in the same session activates screenshot mode again.
    navigate("/jobs?screenshot=1");
    await waitFor(() => {
      expect(document.documentElement.dataset.screenshot).toBe("on");
    });
  });

  test("Settings Screenshot mode toggle turns mode on and off and persists preference", async () => {
    routeConfig(mockApi(), "discovery", { ...DISCOVERY_CONFIG });
    const { user } = renderApp("/settings");
    const nav = await screen.findByRole("navigation", { name: "Settings sections" });
    await user.click(within(nav).getByRole("button", { name: "Screenshot mode" }));

    const toggle = await screen.findByRole("switch", { name: "Blur identifying details" });
    expect(toggle.getAttribute("aria-checked")).toBe("false");
    await user.click(toggle);

    expect(toggle.getAttribute("aria-checked")).toBe("true");
    expect(usePreferences.getState().screenshotMode).toBe(true);
    expect(document.documentElement.dataset.screenshot).toBe("on");
    expect(
      screen.getAllByRole("button", { name: /Screenshot mode active/ }).length,
    ).toBeGreaterThan(0);

    await user.click(toggle);
    expect(toggle.getAttribute("aria-checked")).toBe("false");
    expect(usePreferences.getState().screenshotMode).toBe(false);
    expect("screenshot" in document.documentElement.dataset).toBe(false);
  });

  test("Command palette toggles screenshot mode and blurs projects while active", async () => {
    mockApi();
    const { user } = renderApp("/nope");
    seedStream({
      projects: makeProjectsState([
        makeProject("synth-pal", { name: "SYNTH_PALETTE_PROJ", summary: "SYNTH_PALETTE_SUMMARY" }),
      ]),
    });

    await user.keyboard("{Control>}k{/Control}");
    let dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("option", { name: /Turn on screenshot mode/ }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(usePreferences.getState().screenshotMode).toBe(true);

    // Reopen palette in screenshot mode: project details are blurred and action offers Turn off.
    await user.keyboard("{Control>}k{/Control}");
    dialog = await screen.findByRole("dialog");
    const projNode = within(dialog).getByText("SYNTH_PALETTE_PROJ");
    expect(projNode.closest('[data-blurred="true"]')).not.toBeNull();
    await user.click(within(dialog).getByRole("option", { name: /Turn off screenshot mode/ }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(usePreferences.getState().screenshotMode).toBe(false);
  });
});
