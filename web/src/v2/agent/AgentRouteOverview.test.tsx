import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { AgentRouteLoading, AgentRouteOverview } from "./AgentRouteOverview";

describe("V2 agent route overviews", () => {
  it.each([
    ["models", "Model assignments"],
    ["cron", "Scheduled work"],
    ["skills", "Workspace playbook"],
    ["plugins", "Runtime extensions"],
    ["mcp", "Tool connections"],
  ] as const)("labels the %s overview without inventing metrics", (screen, title) => {
    const html = renderToStaticMarkup(<AgentRouteOverview screen={screen} />);
    expect(html).toContain(title);
    expect(html).toContain("aria-labelledby=");
    expect(html).not.toContain("<dl");
    expect(html).not.toContain("Connected");
  });

  it("preserves known zero and only renders data passed by the live route", () => {
    const html = renderToStaticMarkup(<AgentRouteOverview screen="mcp" stats={[{ label: "Configured", value: 0 }]} />);
    expect(html).toContain("<dt>Configured</dt><dd>0</dd>");
    expect(html).not.toContain(">Enabled<");
  });

  it("identifies the loading state without substituting an empty state", () => {
    const html = renderToStaticMarkup(<AgentRouteLoading screen="cron"><i aria-hidden="true" /></AgentRouteLoading>);
    expect(html).toContain('data-v2-agent-page="cron"');
    expect(html).toContain('role="status"');
    expect(html).toContain("Loading scheduled work…");
    expect(html).not.toContain("<dl");
  });
});
