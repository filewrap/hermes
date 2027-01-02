import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { IdentityFacts, IdentityIndex, IdentityLayout } from "./IdentityLayout";

describe("V2 identity workbench composition", () => {
  it("renders the native children alone in V1, without initializing the V2 sidebar", () => {
    const native = <section><button type="button">Native control</button></section>;
    expect(renderToStaticMarkup(
      <IdentityLayout enabled={false} sidebar={<aside>V2 index</aside>}>{native}</IdentityLayout>,
    )).toBe(renderToStaticMarkup(native));
  });

  it("keeps route actions in the V2 body and exposes the read-only index as buttons", () => {
    const html = renderToStaticMarkup(
      <IdentityLayout enabled sidebar={<IdentityIndex label="System sections" sections={[{ id: "gateway", label: "Gateway" }]} />}>
        <section id="gateway"><button type="button">Native control</button></section>
      </IdentityLayout>,
    );
    expect(html).toContain('<nav class="hi-index" aria-label="System sections">');
    expect(html).toContain('<button type="button"><span>Gateway</span>');
    expect(html).toContain('<section id="gateway"><button type="button">Native control</button>');
  });

  it("preserves zero separately from unavailable counts in summary facts", () => {
    expect(renderToStaticMarkup(
      <IdentityFacts entries={[{ label: "Profiles", value: 0 }, { label: "Gateway", value: "Unavailable" }]} />,
    )).toContain("<dt>Profiles</dt><dd>0</dd></div><div><dt>Gateway</dt><dd>Unavailable</dd>");
  });
});
