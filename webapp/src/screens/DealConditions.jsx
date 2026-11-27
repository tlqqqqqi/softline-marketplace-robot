import React from "react";
import { ExtLink, Section } from "../app/ui.jsx";

// DealDetail.extra_conditions: card fields (delivery, КП validity, requirements), conditions found in the
// documents (each with its verified quote) and a short summary per read document.
export function DealConditions({ extra }) {
  const conditions = extra?.conditions || [];
  const summaries = extra?.doc_summaries || [];
  const listId = React.useId();
  return <Section title="Дополнительные условия">
    {conditions.length === 0 && summaries.length === 0 &&
      <p className="muted">Пока особых условий не найдено: документы не читались или в них ничего необычного.</p>}
    {conditions.length > 0 && <ul className="checks">{conditions.map((c, i) => <li key={i}>
      {c.label && <span className="check-title">{c.label}</span>}
      <span className="why">{c.text}</span>
      {c.source === "docs" && c.quote && <blockquote className="evidence">
        <span>{c.quote}</span>
        {c.source_name && <span className="muted"> - {c.source_name}</span>}
        {c.source_url && <> <ExtLink href={c.source_url}>Источник</ExtLink></>}
      </blockquote>}
      {c.source === "card" && <span className="muted"> - карточка лота</span>}
    </li>)}</ul>}
    {summaries.length > 0 && <>
      <h3 id={listId}>Документы кратко</h3>
      <ul className="doc-list" aria-labelledby={listId}>{summaries.map((s, i) => <li key={i}>
        {s.url ? <ExtLink href={s.url}>{s.name}</ExtLink> : <strong>{s.name}</strong>}{": "}{s.summary}
      </li>)}</ul>
    </>}
  </Section>;
}
