import { describe, expect, it } from "vitest";
import { canPreviewText, decodeTextPreview, splitLogLine } from "./inspectText";

describe("read-only workspace inspection", () => {
  it("accepts explicit text MIME types but not image, binary or missing declarations", () => {
    expect(canPreviewText("text/plain; charset=utf-8")).toBe(true);
    expect(canPreviewText("application/problem+json")).toBe(true);
    expect(canPreviewText("application/octet-stream")).toBe(false);
    expect(canPreviewText("image/svg+xml")).toBe(false);
    expect(canPreviewText(null)).toBe(false);
  });
  it("returns decoded text only, never dereferencing the supplied URL", () => {
    expect(decodeTextPreview("data:text/html;base64," + btoa("<b>plain text</b>"))).toBe("<b>plain text</b>");
    expect(decodeTextPreview("https://example.invalid/preview")).toBeNull();
    expect(decodeTextPreview("data:text/plain;base64," + btoa("\u0000bin"))).toBeNull();
    expect(decodeTextPreview("data:text/plain;base64," + btoa("\xff"))).toBeNull();
  });
  it("splits only a structured log prefix, preserving the actual message text", () => {
    expect(splitLogLine("2026-12-20 09:00:02,000 INFO parse_errors=0")).toEqual({
      date: "2026-12-20 09:00:02,000", level: "INFO", message: "parse_errors=0",
    });
    expect(splitLogLine("Traceback (ERROR)")).toEqual({ date: "", level: "", message: "Traceback (ERROR)" });
  });
});
