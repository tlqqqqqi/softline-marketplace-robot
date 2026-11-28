import React from "react";
import { sameText } from "../app/format.js";
import { Section } from "../app/ui.jsx";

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

// DealDetail.extra_conditions: the three chips, then the conditions found in the documents that «Условия» does not
// already show (`shown`: the values there). Card rows repeat «Условия» and are left out; the verified quote and its
// document are the condition's tooltip, no source lines.
export function DealConditions({ extra, shown = [] }) {
  const flags = extra?.flags || [];
  const conditions = (extra?.conditions || []).filter((c) => c.source === "docs" && !shown.some((v) => sameText(c.text, v)));
  return <Section title="Дополнительные условия">
    <Flags flags={flags} />
    {flags.length === 0 && conditions.length === 0 &&
      <p className="muted">Пока особых условий не найдено: документы не читались или в них ничего необычного.</p>}
    {conditions.length > 0 && <ul aria-label="Условия из документов" style={LIST_STYLE}>{conditions.map((c, i) =>
      <li key={i} title={c.quote ? "«" + c.quote + "»" + (c.source_name ? " - " + c.source_name : "") : undefined}>{c.text}</li>)}</ul>}
  </Section>;
}

const LIST_STYLE = { margin: 0, paddingLeft: "var(--sp-4)", display: "grid", gap: "var(--sp-1)" };
