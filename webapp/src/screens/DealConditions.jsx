import React from "react";
import { ExtLink, Section } from "../app/ui.jsx";

// chip state -> [visible text, its spoken name, chip kind]
const FLAG_STATE = { yes: ["да", "да", "warn"], no: ["нет", "нет", "ok"], unknown: ["?", "не раскрыто", "unknown"] };

function flagTitle(f) {
  const lines = [f.hint];
  if (f.state === "unknown") lines.push("не раскрыто: ни карточка лота, ни прочитанные документы этого не говорят");
  else if (f.source === "card") lines.push("карточка лота" + (f.quote ? ": " + f.quote : ""));
  else if (f.quote) lines.push("«" + f.quote + "»" + (f.source_name ? " - " + f.source_name : ""));
  else lines.push("по прочитанным документам");
  return lines.join("\n");
}

// Three chips «Доставка включена», «Без встречных условий», «Дополнительные требования»: да / нет / ? with the
// evidence in the tooltip (DealDetail.extra_conditions.flags, mprobot.core.deal_flags).
const FLAGS_STYLE = { listStyle: "none", margin: "0 0 var(--sp-3)", padding: 0, display: "flex", flexWrap: "wrap", gap: "var(--sp-2)" };

function Flags({ flags }) {
  if (!flags.length) return null;
  return <ul className="cond-flags" aria-label="Ключевые условия" style={FLAGS_STYLE}>{flags.map((f) => {
      const [text, spoken, kind] = FLAG_STATE[f.state] || FLAG_STATE.unknown;
      return <li key={f.key} className={"chip chip-" + kind} title={flagTitle(f)} tabIndex={0}>
        {f.label}: <span aria-label={spoken}>{text}</span>
      </li>;
    })}</ul>;
}

// DealDetail.extra_conditions: the three chips, card fields (delivery, КП validity, requirements), conditions found
// in the documents (each with its verified quote) and a short summary per read document.
export function DealConditions({ extra }) {
  const conditions = extra?.conditions || [];
  const summaries = extra?.doc_summaries || [];
  const listId = React.useId();
  return <Section title="Дополнительные условия">
    <Flags flags={extra?.flags || []} />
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
