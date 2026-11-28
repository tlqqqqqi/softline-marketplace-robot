import React from "react";
import { UNKNOWN, kb, money, mskTime } from "../app/format.js";
import { Chip, Section } from "../app/ui.jsx";

const QSTATUS = { draft: "черновик", issued: "выпущено", stale: "устарело", superseded: "заменено" };

// The editable line field each missing value points at (the aria-labels of the inputs in «Позиции»).
const FIELD_LABEL = {
  qty: "Количество, позиция ",
  unit_price: "Цена за единицу, позиция ",
  offer: "Цена за единицу, позиция ",
  vat_mode: "НДС, позиция ",
};
const LINE_FIELDS = new Set(Object.keys(FIELD_LABEL));
// informational notes (kp_notes) that point at a line field; they never block the КП
const NOTE_LABEL = { price_tier: "Цена за единицу, позиция " };

function fieldFor(m) {
  const label = FIELD_LABEL[m.field] || NOTE_LABEL[m.field];
  if (m.position == null || !label) return null;
  return document.querySelector(`[aria-label="${label}${m.position + 1}"]`);
}

function goTo(m) {
  const el = fieldFor(m);
  if (!el) return;
  el.scrollIntoView?.({ behavior: "smooth", block: "center" });
  el.focus();
}

const VAT_CHOICES = [["0.22", "22%"], ["exempt", "Без НДС"]];
const num = (v) => String(v).replace(",", ".").replace(/\s/g, "");
const okNum = (v, positive) => v !== "" && Number.isFinite(Number(v)) && (positive ? Number(v) > 0 : Number(v) >= 0);
// the quote-line field a missing value is filled into (PATCH /api/deals/{id}/prices)
const EDIT_FIELD = { vat_mode: "vat_rate", qty: "qty", unit_price: "unit_price", offer: "unit_price" };

// The changed line fields from the checklist drafts, one entry per line; null while a typed value is invalid.
export function checklistEdits(missing, drafts) {
  const byLine = new Map();
  for (const m of missing) {
    const field = EDIT_FIELD[m.field];
    const raw = drafts[m.field + ":" + m.position];
    if (!field || raw === undefined || raw === "") continue;
    let v = raw;
    if (field !== "vat_rate") {
      v = num(raw);
      if (!okNum(v, field === "qty")) return null;
    }
    byLine.set(m.position, { ...(byLine.get(m.position) || { position: m.position }), [field]: v });
  }
  return [...byLine.values()].sort((x, y) => x.position - y.position);
}

function MissingInput({ m, value, onChange }) {
  if (m.field === "vat_mode") {
    return <select className="price vat" aria-label={m.label} value={value ?? ""} onChange={(e) => onChange(e.target.value)}>
      <option value="" disabled>выберите</option>
      {VAT_CHOICES.map(([v, label]) => <option key={v} value={v}>{label}</option>)}
    </select>;
  }
  return <input className="price" inputMode="decimal" aria-label={m.label} value={value ?? ""}
    placeholder={m.field === "qty" ? "кол-во" : "₽ за ед. без НДС"} onChange={(e) => onChange(e.target.value)} />;
}

// «Чего не хватает для КП»: every missing value; a line value is filled in right here and saved with one button
// (`onSave(lines)`, the same price edit as «Позиции»). Values that cannot be typed in stay text.
export function KpChecklist({ missing, onSave, busy = false }) {
  const [drafts, setDrafts] = React.useState({});
  if (!missing.length) return null;
  const fillable = (m) => m.editable && m.position != null && EDIT_FIELD[m.field] && onSave;
  const edits = checklistEdits(missing.filter(fillable), drafts);
  const any = missing.some(fillable);
  return <div className="kp-missing" role="group" aria-label="Чего не хватает для КП">
    <h3 style={{ fontSize: "var(--fs-s)", margin: "var(--sp-2) 0" }}>Чего не хватает для КП</h3>
    <ul style={{ margin: 0, paddingLeft: "1.2em", display: "grid", gap: "var(--sp-2)" }}>{missing.map((m, i) => <li key={i}>
      {fillable(m)
        ? <label style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: "var(--sp-2)" }}>
          <span>{m.label}</span>
          <MissingInput m={m} value={drafts[m.field + ":" + m.position]}
            onChange={(v) => setDrafts({ ...drafts, [m.field + ":" + m.position]: v })} />
        </label>
        : <span>{m.label}</span>}
    </li>)}</ul>
    {any && <div className="actions">
      <button type="button" className="btn btn-s btn-primary" disabled={busy || !edits || edits.length === 0}
        onClick={async () => { await onSave(edits); setDrafts({}); }}>Сохранить</button>
      {edits === null && <span className="muted">Введите число</span>}
    </div>}
  </div>;
}

// «Обратите внимание»: information for the manager that does not block the КП (e.g. a price-tier check).
export function KpNotes({ notes }) {
  if (!notes.length) return null;
  return <div className="kp-notes" role="note" aria-label="Обратите внимание">
    <h3 style={{ fontSize: "var(--fs-s)", margin: "var(--sp-2) 0" }}>Обратите внимание</h3>
    <ul style={{ margin: 0, paddingLeft: "1.2em" }}>{notes.map((m, i) => <li key={i}>
      {m.editable && NOTE_LABEL[m.field]
        ? <a href={"#kp-" + m.field + "-" + m.position} onClick={(e) => { e.preventDefault(); goTo(m); }}>{m.label}</a>
        : <span>{m.label}</span>}
    </li>)}</ul>
  </div>;
}

// A pie that fills with the build progress, with «NN% - step» beside it.
export function KpProgress({ progress }) {
  const pct = Math.max(0, Math.min(100, Number(progress?.pct ?? 5)));
  const step = progress?.step || "в очереди";
  const r = 14, c = 2 * Math.PI * r;
  return <div className="kp-progress" role="progressbar" aria-label="Формирование КП" aria-valuemin={0}
    aria-valuemax={100} aria-valuenow={pct} aria-valuetext={`${pct}% - ${step}`}
    style={{ display: "flex", alignItems: "center", gap: "var(--sp-2)", margin: "var(--sp-2) 0" }}>
    <svg width="36" height="36" viewBox="0 0 36 36" aria-hidden="true">
      <circle cx="18" cy="18" r={r} fill="none" stroke="var(--c-line)" strokeWidth="6" />
      <circle cx="18" cy="18" r={r} fill="none" stroke="var(--c-brand)" strokeWidth="6"
        strokeDasharray={`${(c * pct) / 100} ${c}`} transform="rotate(-90 18 18)"
        style={{ transition: "stroke-dasharray .4s ease" }} />
    </svg>
    <span>{pct}% - {step}</span>
  </div>;
}

// Whether the button may be pressed, its caption and the hint when it may not.
export function kpAction({ quote, missing, ready, pending, busy }) {
  const again = quote ? "Пересобрать КП" : "Сформировать КП";
  if (pending || busy) return { label: again, enabled: false, hint: null };
  if (ready) return { label: again, enabled: true, hint: null };
  // the values are filled in on a draft's lines: with none yet, the button builds one to fill in
  const needDraft = missing.length > 0 && missing.every((m) => LINE_FIELDS.has(m.field) && !m.editable);
  if (needDraft) return { label: "Создать черновик КП", enabled: true, hint: "Будет создан черновик: в нём можно указать недостающие значения" };
  const fixable = missing.some((m) => m.editable && LINE_FIELDS.has(m.field));
  return {
    label: again, enabled: false,
    hint: fixable ? "Заполните значения в списке «Чего не хватает для КП» и нажмите «Сохранить»" : "КП сейчас не сформировать: см. список ниже",
  };
}

export function Kp({ d, progress, busy, onBuild, onSaveMissing, readOnly = false }) {
  const quote = d.quote;
  const pending = d.kp_status === "pending";
  const missing = d.kp_missing || [];
  const ready = d.kp_ready !== false; // an API without the checklist: as before
  const act = readOnly ? { label: "", enabled: false, hint: null } : kpAction({ quote, missing, ready, pending, busy });
  const showProgress = !readOnly && (pending || progress?.state === "queued" || progress?.state === "building");
  return <Section title="КП" aside={!readOnly && <button className="btn btn-s" onClick={onBuild} disabled={!act.enabled}
    title={act.hint || undefined}>{act.label}</button>}>
    {showProgress && <div role="status">
      <Chip kind="unknown">КП формируется</Chip>
      <KpProgress progress={progress} />
    </div>}
    {!pending && act.hint && <p className="muted">{act.hint}</p>}
    {!pending && quote?.refusal && <p role="alert" className="error">КП не выпущено. Причина: {quote.refusal}.</p>}
    {!pending && !readOnly && <KpChecklist missing={missing} onSave={onSaveMissing} busy={busy} />}
    {!pending && !readOnly && <KpNotes notes={d.kp_notes || []} />}
    {!quote ? !pending && <p className="muted">КП ещё не сформировано.</p> : <>
      <p>Ревизия {quote.revision} · {QSTATUS[quote.status]} · {quote.source === "auto" ? "автоматически" : "менеджер"} · {mskTime(quote.created_at)}</p>
      <dl className="kv">
        <dt>Итого без НДС</dt><dd>{money(quote.total_ex_vat)}</dd>
        <dt>НДС</dt><dd>{money(quote.vat_total)}</dd>
        <dt>Итого с НДС</dt><dd>{money(quote.total_with_vat)}</dd>
        <dt>Действует до</dt><dd>{quote.valid_until ? quote.valid_until.split("-").reverse().join(".") : UNKNOWN}</dd>
      </dl>
      <div className="actions">{quote.files.map((f) => <a key={f.url} className="btn" href={f.url} download>Скачать {f.kind.toUpperCase()} ({kb(f.size_bytes)})</a>)}</div>
    </>}
  </Section>;
}
