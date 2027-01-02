// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import DashboardReference from "./DashboardReference";
import { referenceModel } from "./referenceModel";

const fetchDoc = vi.hoisted(() => vi.fn());
vi.mock("@/lib/api", () => ({ authedFetch: fetchDoc, HERMES_BASE_PATH: "/mounted" }));
vi.mock("@/plugins", () => ({ PluginSlot: () => null }));

let root: Root;
let host: HTMLDivElement;
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
beforeEach(() => { host = document.createElement("div"); root = createRoot(host); });
afterEach(async () => { await act(async () => root.unmount()); vi.resetAllMocks(); });

it("ignores unsupported fields and never follows remote references", () => {
  const result = referenceModel({ openapi: "3.1.0", paths: {
    "/real": { get: { summary: "Read alert", responses: { "200": {} } }, parameters: [] },
    "/external": { $ref: "https://example.invalid/spec" },
  }});
  expect(result).toEqual([{ method: "GET", path: "/real", summary: "Read alert", description: "", responses: ["200"] }]);
  expect(() => referenceModel({ paths: [] })).toThrow("OpenAPI");
});
it("only requests the mounted server reference, pages it, and preserves outgoing links", async () => {
  const paths = Object.fromEntries(Array.from({ length: 15 }, (_, i) => ["/r" + i, { post: { summary: "Item " + i } }]));
  fetchDoc.mockResolvedValue({ ok: true, json: async () => ({ openapi: "3.1.0", paths }) });
  await act(async () => root.render(<DashboardReference />));
  expect(fetchDoc).toHaveBeenCalledWith("/openapi.json", expect.objectContaining({ redirect: "error" }));
  expect(host.querySelectorAll("details")).toHaveLength(10);
  const next = [...host.querySelectorAll("button")].find(b => b.textContent === "Next");
  await act(async () => next?.click());
  expect(host.querySelectorAll("details")).toHaveLength(5);
  expect(host.textContent).toContain("/r14");
  expect(fetchDoc).toHaveBeenCalledTimes(1);
  expect(host.querySelector('a[href="/mounted/docs"]')?.getAttribute("target")).toBe("_blank");
  expect(host.querySelector("iframe")).toBe(null);
});
it("reports permission denial rather than manufacturing an index", async () => {
  fetchDoc.mockResolvedValue({ ok: false, status: 403 });
  await act(async () => root.render(<DashboardReference />));
  expect(host.textContent).toContain("HTTP 403");
  expect(host.querySelectorAll("details")).toHaveLength(0);
});
