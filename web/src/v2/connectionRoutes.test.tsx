// @vitest-environment jsdom
import { act, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import ChannelsPage from "@/pages/ChannelsPage";
import DocsPage, { HERMES_DOCS_URL } from "@/pages/DocsPage";
import PairingPage from "@/pages/PairingPage";
import WebhooksPage from "@/pages/WebhooksPage";
import { DashboardVersionContext } from "./dashboardVersion";

const api = vi.hoisted(() => ({
  getMessagingPlatforms: vi.fn(),
  getPairing: vi.fn(),
  approvePairing: vi.fn(),
  getWebhooks: vi.fn(),
  setWebhookEnabled: vi.fn(),
}));
const header = vi.hoisted(() => ({ setEnd: vi.fn() }));
vi.mock("@/lib/api", () => ({ api }));
vi.mock("@/contexts/usePageHeader", () => ({ usePageHeader: () => header }));
vi.mock("@/plugins", () => ({ PluginSlot: () => null }));

let root: Root;
let container: HTMLDivElement;
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

beforeEach(() => {
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
});
afterEach(async () => {
  await act(async () => { root.unmount(); });
  container.remove();
  vi.resetAllMocks();
});

async function version(page: ReactNode, value: "v1" | "v2") {
  await act(async () => {
    root.render(
      <DashboardVersionContext.Provider value={value}>
        <div data-hermes-dashboard-version={value}>{page}</div>
      </DashboardVersionContext.Provider>,
    );
  });
}

async function clickText(label: string) {
  const control = [...container.querySelectorAll("button")].find(b => b.textContent?.trim() === label);
  expect(control).toBeTruthy();
  await act(async () => { control?.click(); });
}

it("adds a channel health desk without remounting the installed channel controls", async () => {
  api.getMessagingPlatforms.mockResolvedValue({
    platforms: [{
      id: "qqbot", name: "QQ", description: "QQ transport", docs_url: "", enabled: true,
      configured: true, gateway_running: true, state: "connected", env_vars: [],
    }], available: [],
  });
  await version(<ChannelsPage />, "v1");
  const toggle = container.querySelector('[aria-label="Enable QQ"]');
  expect(toggle).not.toBeNull();
  expect(container.querySelector("[aria-label='Channel overview']")).toBeNull();

  await version(<ChannelsPage />, "v2");
  expect(container.querySelector("[aria-label='Channel overview']")?.textContent).toContain("Connected1");
  expect(container.querySelector('[aria-label="Enable QQ"]')).toBe(toggle);
  expect(api.getMessagingPlatforms).toHaveBeenCalledTimes(1);
});

it("keeps a pairing approval bound to its platform and request in V2", async () => {
  api.getPairing.mockResolvedValue({
    pending: [{ platform: "telegram", user_id: "107", request_id: "request-3", user_name: "Applicant" }],
    approved: [{ platform: "telegram", user_id: "205" }],
  });
  api.approvePairing.mockResolvedValue({ ok: true });
  await version(<PairingPage />, "v2");

  expect(container.querySelector('[aria-label="Pending pairing requests"]')?.textContent).toContain("Applicant");
  expect(container.querySelector('[aria-label="Approved pairing users"]')?.textContent).toContain("205");
  await clickText("Approve");
  expect(api.approvePairing).toHaveBeenCalledExactlyOnceWith("telegram", "request-3");
});

it("keeps webhook toggles wired and changes only the target subscription", async () => {
  api.getWebhooks.mockResolvedValue({
    enabled: true,
    subscriptions: [{ name: "Build", enabled: true, deliver: "log", events: ["push"], url: "https://example.invalid/hook" }],
  });
  api.setWebhookEnabled.mockResolvedValue({ ok: true });
  await version(<WebhooksPage />, "v2");

  expect(container.querySelector('[aria-label="Webhook subscriptions"]')?.textContent).toContain("Build");
  expect(container.querySelector('[aria-labelledby="hv2-webhook-state"]')?.textContent).toContain("Enabled subscriptions1 / 1");
  await clickText("Disable");
  expect(api.setWebhookEnabled).toHaveBeenCalledExactlyOnceWith("Build", false);
});

it("retains the official iframe and its isolation when switching reader presentation", async () => {
  await version(<DocsPage />, "v1");
  const frame = container.querySelector("iframe");
  const sandbox = frame?.getAttribute("sandbox");
  const referrerPolicy = frame?.getAttribute("referrerpolicy");
  expect(frame?.src).toBe(HERMES_DOCS_URL);
  expect(sandbox).toBeTruthy();
  expect(referrerPolicy).toBeTruthy();

  await version(<DocsPage />, "v2");
  expect(container.querySelector("iframe")).toBe(frame);
  expect(frame?.getAttribute("sandbox")).toBe(sandbox);
  expect(frame?.getAttribute("referrerpolicy")).toBe(referrerPolicy);
  expect(container.querySelector(".hv2-docs-guide a")?.getAttribute("href")).toBe(HERMES_DOCS_URL);
});
