import { useEffect, useId, useMemo, useState } from "react";
import { ChevronRight, ExternalLink, Search } from "lucide-react";
import { authedFetch, HERMES_BASE_PATH } from "@/lib/api";
import { PluginSlot } from "@/plugins";
import { referenceModel, type Operation } from "./referenceModel";
import "./reference.css";

const GUIDE = "https://hermes-agent.nousresearch.com/docs/";
const SIZE = 10;
type ReferenceState = { operations: Operation[] } | { error: string } | null;

function OperationRow({ operation: op }: { operation: Operation }) {
  return <details className="hv2-reference-op">
    <summary><span className="hv2-reference-method">{op.method}</span>
      <span><code>{op.path}</code>{op.summary && <span>{op.summary}</span>}</span>
      <ChevronRight size={16} aria-hidden="true" /></summary>
    <div className="hv2-reference-detail">
      {op.description && <p>{op.description}</p>}
      {op.responses.length > 0 && <p><strong>Response codes:</strong> {op.responses.join(", ")}</p>}
      {!op.description && !op.responses.length && <p>No further detail is listed for this operation.</p>}
    </div>
  </details>;
}

function EndpointIndex({ operations }: { operations: Operation[] }) {
  const fieldId = useId();
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(0);
  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return q ? operations.filter(op =>
      (op.method + " " + op.path + " " + op.summary).toLowerCase().includes(q)) : operations;
  }, [operations, query]);
  const start = page * SIZE;
  return <>
    <label className="hv2-reference-search" htmlFor={fieldId}>
      <Search size={17} aria-hidden="true" />
      <span className="sr-only">Search endpoints</span>
      <input type="search" id={fieldId} value={query} placeholder="Search by path, method or name"
        onChange={e => { setQuery(e.target.value); setPage(0); }} />
    </label>
    <div className="hv2-reference-index">
      <div className="hv2-reference-count" role="status">
        {filtered.length ? (start + 1) + "–" + Math.min(start + SIZE, filtered.length) + " of " + filtered.length + " endpoints" :
          query.trim() ? "No matching endpoints." : "This server lists no endpoints."}
      </div>
      {filtered.slice(start, start + SIZE).map(op => <OperationRow key={op.method + op.path} operation={op} />)}
    </div>
    {filtered.length > SIZE && <nav className="hv2-reference-pager" aria-label="Endpoint pages">
      <button type="button" disabled={!page} onClick={() => setPage(page - 1)}>Previous</button>
      <button type="button" disabled={start + SIZE >= filtered.length} onClick={() => setPage(page + 1)}>Next</button>
    </nav>}
  </>;
}

export default function DashboardReference() {
  const [state, setState] = useState<ReferenceState>(null);
  useEffect(() => {
    const controller = new AbortController();
    async function readReference() {
      try {
        const response = await authedFetch("/openapi.json", { signal: controller.signal, redirect: "error" });
        if (!response.ok) throw new Error("This server returned HTTP " + response.status + ".");
        const operations = referenceModel(await response.json());
        if (!controller.signal.aborted) setState({ operations });
      } catch (error) {
        if (!controller.signal.aborted) setState({ error: error instanceof Error ? error.message : "The request failed." });
      }
    }
    void readReference();
    return () => controller.abort();
  }, []);
  return <section className="hv2-reference" aria-label="Dashboard documentation">
    <PluginSlot name="docs:top" />
    <header>
      <h2>API reference</h2>
      <p>Browse the endpoints this dashboard server exposes. Opening an entry shows its documentation without running it.</p>
      <div className="hv2-reference-links">
        <a href={HERMES_BASE_PATH + "/docs"} target="_blank" rel="noopener noreferrer">Open Swagger UI <ExternalLink size={14} aria-hidden="true" /></a>
        <a href={GUIDE} target="_blank" rel="noopener noreferrer">Hermes manual <ExternalLink size={14} aria-hidden="true" /></a>
      </div>
    </header>
    {state === null ? <p role="status">Loading server reference…</p> :
      "error" in state ? <p role="status">API reference unavailable. {state.error}</p> :
      <EndpointIndex operations={state.operations} />}
    <PluginSlot name="docs:bottom" />
  </section>;
}
