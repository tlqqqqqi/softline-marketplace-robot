import React from "react";
import { request } from "../app/api.js";
import { mskTime } from "../app/format.js";
import { Chip, ExtLink, Section } from "../app/ui.jsx";

// GET/POST /api/deals/{id}/read-docs -> DocsReadOut (state, docs, facts with quotes)
const readDocs = {
  status: (id) => request("GET", "/api/deals/" + id + "/read-docs"),
  start: (id) => request("POST", "/api/deals/" + id + "/read-docs"),
};

const STATE = {
  never: ["не читались", "unknown"],
  queued: ["в очереди", "warn"],
  running: ["читаются", "warn"],
  ok: ["прочитаны", "ok"],
  failed: ["ошибка чтения", "bad"],
  no_docs: ["документов нет", "unknown"],
  unavailable: ["не удалось открыть", "bad"],
};
const ACTIVE = new Set(["queued", "running"]);

function usePoll(id, read, setRead, pollMs, pollLimit, onDone) {
  const active = ACTIVE.has(read?.state);
  React.useEffect(() => {
    if (!active) return undefined;
    let live = true;
    let left = pollLimit;
    let timer;
    const step = async () => {
      if (!live) return;
      try {
        const next = await readDocs.status(id);
        if (!live) return;
        setRead(next);
        if (!ACTIVE.has(next.state)) { onDone?.(); return; }
      } catch { /* keep polling: a transient error is not the result */ }
      if (--left > 0) timer = setTimeout(step, pollMs);
    };
    timer = setTimeout(step, pollMs);
    return () => { live = false; clearTimeout(timer); };
  }, [active, id, pollMs, pollLimit]); // eslint-disable-line react-hooks/exhaustive-deps
}

function DocList({ docs, links }) {
  if (docs.length) {
    return <ul className="doc-list">{docs.map((x, i) => <li key={x.url + i}>
      <ExtLink href={x.url}>{x.name}</ExtLink>{" "}
      {x.ok ? <Chip kind="ok">прочитан</Chip> : <Chip kind="bad">{x.error || "не прочитан"}</Chip>}
      {x.truncated && <span className="muted"> (прочитано не целиком)</span>}
    </li>)}</ul>;
  }
  if (links.length) {
    return <ul className="doc-list">{links.map((x) => <li key={x.url}><ExtLink href={x.url}>{x.name}</ExtLink></li>)}</ul>;
  }
  return <p className="muted">Документов нет</p>;
}

function FoundFacts({ facts }) {
  if (!facts.length) return null;
  return <dl className="kv">{facts.map((f) => <React.Fragment key={f.key}>
    <dt>{f.label}</dt>
    <dd>
      {f.value === "не раскрыто" ? <span className="muted">{f.value}</span> : f.value}
      {f.from_docs && f.value !== "не раскрыто" && <span className="muted"> - из документов</span>}
      {f.quote && <blockquote className="evidence">
        <span>{f.quote}</span>
        {f.source_name && <span className="muted"> - {f.source_name}</span>}
        {f.source_url && <> <ExtLink href={f.source_url}>Источник</ExtLink></>}
      </blockquote>}
    </dd>
  </React.Fragment>)}</dl>;
}

// The deal page «Документы» block: read status, «Прочитать документы», per-document result, facts with quotes.
export function DealDocs({ dealId, initial, links = [], onDone, pollMs = 3000, pollLimit = 100, readOnly = false }) {
  const [read, setRead] = React.useState(initial || { state: "never", docs: [], facts: [], risks: [] });
  const [busy, setBusy] = React.useState(false);
  const [err, setErr] = React.useState(null);
  React.useEffect(() => { if (initial) setRead(initial); }, [initial]);
  usePoll(dealId, readOnly ? {} : read, setRead, pollMs, pollLimit, onDone);

  const start = async () => {
    setBusy(true); setErr(null);
    try { setRead(await readDocs.start(dealId)); }
    catch (e) { setErr(e?.status === 409 || e?.status === 422 ? e.message : "Не удалось запустить чтение. Попробуйте ещё раз"); }
    finally { setBusy(false); }
  };
  const [label, kind] = STATE[read.state] || STATE.never;
  const active = ACTIVE.has(read.state);
  const canRead = !readOnly && links.length > 0 && read.state !== "no_docs";
  const button = canRead && <button className="btn btn-s" disabled={busy || active} onClick={start}>
    {active ? "Читаем..." : read.state === "never" ? "Прочитать документы" : "Прочитать заново"}
  </button>;

  return <Section title="Документы" aside={button}>
    <p className="meta">
      <Chip kind={kind}>{label}</Chip>
      {read.finished_at && !active && <span className="muted">{mskTime(read.finished_at)} МСК</span>}
      {active && <span className="muted">критерии пересчитаются после чтения</span>}
    </p>
    {read.note && <p className="muted">{read.note}</p>}
    {err && <div role="alert" className="error">{err}</div>}
    <DocList docs={read.docs || []} links={links} />
    <FoundFacts facts={read.facts || []} />
    {read.risks?.length > 0 && <p><strong>Риски:</strong> {read.risks.join("; ")}</p>}
  </Section>;
}
