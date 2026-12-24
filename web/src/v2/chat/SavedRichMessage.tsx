import { Fragment, memo, useMemo, useState, createElement, type ReactNode } from "react";
import { Check, Copy } from "lucide-react";
import { badges, documentParts, rawOf, safeLink, type RichNode } from "./richProfile";
import "./richMessage.css";

function CopyAction({ label, text }: { label: string; text: string }) {
  const [notice, setNotice] = useState("");
  async function copy() {
    try {
      if (!navigator.clipboard?.writeText) throw new Error("unavailable");
      await navigator.clipboard.writeText(text);
      setNotice("Copied");
    } catch {
      setNotice("Clipboard unavailable. Select the text to copy.");
    }
  }
  return (
    <span className="hv2-copy-action">
      <button type="button" onClick={copy} title={label}>
        {notice === "Copied" ? <Check size={13} aria-hidden /> : <Copy size={13} aria-hidden />}
        {label}
      </button>
      <span role="status">{notice}</span>
    </span>
  );
}

interface RichScope {
  source: string;
  definitions: ReadonlyMap<string, string>;
  origin: string;
  depth: number;
}

interface RichPart {
  node: RichNode;
  key: string | number;
  value: string;
  children: () => ReactNode;
  scope: RichScope;
}

function asText({ node, key, scope, value }: RichPart) {
  return (
    <Fragment key={key}>
      {badges(value, rawOf(node, scope.source)).map((badge, i) =>
        typeof badge === "string" ? badge : (
          <span className="hv2-prose-tag" key={i} aria-label={`Tag: ${badge.label}`}>{badge.label}</span>
        ),
      )}
    </Fragment>
  );
}

function asLink({ node, key, scope, children }: RichPart) {
  const destination = node.url ?? scope.definitions.get(node.identifier ?? "") ?? "";
  const href = safeLink(destination, scope.origin);
  if (href) return <a href={href} target="_blank" rel="noopener noreferrer" key={key}>{children()}</a>;
  return <span key={key}>{children()}{destination && <small className="hv2-blocked-link"> (link unavailable)</small>}</span>;
}

function asImage({ node, key }: RichPart) {
  return <span className="hv2-unloaded" key={key}>{node.alt ? `Image: ${node.alt} (not loaded)` : "Image not loaded"}</span>;
}

function asCode({ node, key, value }: RichPart) {
  return (
    <section className="hv2-code" key={key} aria-label="Code block">
      <div className="hv2-code-bar">
        <span>{node.lang?.slice(0, 40) || "Plain text"}</span>
        <CopyAction label="Copy rendered code" text={value} />
      </div>
      <pre tabIndex={0}><code>{value}</code></pre>
    </section>
  );
}

function asList({ node, key, children }: RichPart) {
  return node.ordered ? <ol key={key} start={node.start ?? 1}>{children()}</ol> : <ul key={key}>{children()}</ul>;
}

function asListItem({ node, key, children }: RichPart) {
  const checked = node.checked;
  return (
    <li key={key}>
      {typeof checked === "boolean" && (
        <span className="hv2-task-mark" data-checked={checked} role="img" aria-label={checked ? "Completed" : "Incomplete"}>
          {checked && <Check size={10} strokeWidth={2.5} aria-hidden />}
        </span>
      )}
      {children()}
    </li>
  );
}

function asHeading({ node, key, children }: RichPart) {
  const tag = `h${Math.min(6, Math.max(1, node.depth ?? 2))}`;
  return createElement(tag, { key }, children());
}

function tableRow(row: RichNode, scope: RichScope, index: number, heading: boolean) {
  return (
    <tr key={row.position?.start.offset ?? index}>
      {(row.children ?? []).map((cell, i) => {
        const text = richNodes(cell.children ?? [], { ...scope, depth: scope.depth + 1 });
        return heading ? <th key={i} scope="col">{text}</th> : <td key={i}>{text}</td>;
      })}
    </tr>
  );
}

function asTable({ node, key, scope }: RichPart) {
  const [title, ...rows] = node.children ?? [];
  return (
    <div role="region" aria-label="Message table" className="hv2-table-scroll" tabIndex={0} key={key}>
      <table>
        <thead>{title && tableRow(title, scope, 0, true)}</thead>
        <tbody>{rows.map((row, i) => tableRow(row, scope, i, false))}</tbody>
      </table>
    </div>
  );
}

const elements: Readonly<Record<string, string>> = {
  paragraph: "p", emphasis: "em", strong: "strong", delete: "del", blockquote: "blockquote",
};
const renderPart: Readonly<Record<string, (value: RichPart) => ReactNode>> = {
  text: asText,
  heading: asHeading,
  inlineCode: ({ key, value }) => <code key={key}>{value}</code>,
  code: asCode,
  list: asList,
  listItem: asListItem,
  thematicBreak: ({ key }) => <hr key={key} />,
  break: ({ key }) => <br key={key} />,
  link: asLink,
  linkReference: asLink,
  image: asImage,
  imageReference: asImage,
  definition: () => null,
  table: asTable,
};

function richNodes(nodes: readonly RichNode[], scope: RichScope): ReactNode {
  return nodes.map((node, i) => {
    const key = node.position?.start.offset ?? i;
    const value = node.value ?? "";
    const children = () => scope.depth > 70
      ? (rawOf(node, scope.source) ?? value)
      : richNodes(node.children ?? [], { ...scope, depth: scope.depth + 1 });
    if (Object.hasOwn(elements, node.type)) return createElement(elements[node.type], { key }, children());
    if (Object.hasOwn(renderPart, node.type)) return renderPart[node.type]({ node, key, value, children, scope });
    return <span className="hv2-literal" key={key}>{rawOf(node, scope.source) ?? value}</span>;
  });
}

export default memo(function SavedRichMessage({ text }: { text: string }) {
  const content = useMemo(() => {
    try {
      if (text.length > 48000 || text.split(/\r\n|[\r\n]/, 801).length > 800) return null;
      const { pieces, definitions } = documentParts(text);
      const origin = typeof window === "undefined" ? "https://hermes.invalid" : window.location.origin;
      return pieces.map(piece => {
        const children = richNodes(piece.nodes, { source: piece.source, definitions, origin, depth: 0 });
        return piece.title ? (
          <details key={`d${piece.base}`} className="hv2-details">
            <summary>{piece.title}</summary>
            <div>{children}</div>
          </details>
        ) : <Fragment key={`p${piece.base}`}>{children}</Fragment>;
      });
    } catch {
      return null;
    }
  }, [text]);
  return (
    <div className="hv2-rich-message">
      <div className="hv2-prose">{content ?? <pre className="hv2-plain-message">{text}</pre>}</div>
      <CopyAction label="Copy saved text" text={text} />
      <small className="hv2-source-note">Copies the saved reply, which may differ from the original live message.</small>
    </div>
  );
});
