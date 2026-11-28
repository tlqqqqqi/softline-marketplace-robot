import React from "react";
import { UNKNOWN, kb, money, mskTime, qty } from "../app/format.js";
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

// a missing value that is typed in on its quote line (the «Данные для КП» dialog)
export const fillable = (m) => m.editable && m.position != null && Boolean(EDIT_FIELD[m.field]);
const key = (m) => m.field + ":" + m.position;
const INPUT_LABEL = { vat_mode: "НДС, позиция ", qty: "Количество, позиция ", unit_price: "Цена за единицу, ₽ без НДС, позиция ", offer: "Цена за единицу, ₽ без НДС, позиция " };
const HL = { background: "var(--c-warn-soft)" };

function MissingInput({ m, value, onChange }) {
  const label = INPUT_LABEL[m.field] + (m.position + 1);
  if (m.field === "vat_mode") {
    return <select className="price vat" aria-label={label} value={value ?? ""} onChange={(e) => onChange(e.target.value)}>
      <option value="" disabled>выберите</option>
      {VAT_CHOICES.map(([v, l]) => <option key={v} value={v}>{l}</option>)}
    </select>;
  }
  return <input className="price" inputMode="decimal" aria-label={label} value={value ?? ""}
    placeholder={m.field === "qty" ? "кол-во" : "₽"} onChange={(e) => onChange(e.target.value)} />;
}

const vatText = (l) => l.vat == null ? UNKNOWN : Number(l.vat) === 0 ? "Без НДС" : Math.round(Number(l.vat) * 100) + "%";

// «Данные для КП»: what the draft already has (lines, totals, НМЦ) read-only, an input next to every missing value.
// «Сформировать КП» is enabled once all of them are valid; `onSubmit(lines)` saves them and starts the build.
export function KpDataDialog({ d, missing, onSubmit, onClose, returnTo }) {
  const box = React.useRef(null);
  const [drafts, setDrafts] = React.useState({});
  const [busy, setBusy] = React.useState(false);
  const [failed, setFailed] = React.useState(null);
  const need = missing.filter(fillable);
  const edits = checklistEdits(need, drafts);
  const complete = edits !== null && need.every((m) => (drafts[key(m)] ?? "") !== "");
  React.useEffect(() => {
    const opener = returnTo?.current;
    box.current?.querySelector("input, select")?.focus();
    const onKey = (e) => {
      if (e.key === "Escape") { e.preventDefault(); onClose(); return; }
      if (e.key !== "Tab" || !box.current) return;
      const f = [...box.current.querySelectorAll("button:not([disabled]), input, select")];
      if (!f.length) return;
      const first = f[0], last = f[f.length - 1];
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    };
    document.addEventListener("keydown", onKey);
    return () => { document.removeEventListener("keydown", onKey); opener?.focus?.(); };
  }, [onClose, returnTo]);
  const lines = d.quote?.lines || [];
  const at = (pos, ...fields) => need.find((m) => m.position === pos && fields.includes(m.field));
  const cell = (m, shown) => m
    ? <td style={HL}><MissingInput m={m} value={drafts[key(m)]} onChange={(v) => setDrafts({ ...drafts, [key(m)]: v })} /></td>
    : <td className="num">{shown}</td>;
  const others = missing.filter((m) => !fillable(m));
  const submit = async () => {
    setBusy(true); setFailed(null);
    // a failure keeps the dialog open with the typed values
    try { setFailed((await onSubmit(edits)) || null); } finally { setBusy(false); }
  };
  return <div className="modal-backdrop" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
    <div className="modal" role="dialog" aria-modal="true" aria-labelledby="kp-data-title" ref={box}>
      <button type="button" className="modal-x" aria-label="Закрыть" onClick={onClose}>×</button>
      <h2 id="kp-data-title">Данные для КП</h2>
      <p className="muted">Заполните выделенные значения: они сохранятся в черновике КП, затем КП будет сформировано.</p>
      <table className="table stack">
        <thead><tr><th>#</th><th>Позиция</th><th className="num">Кол-во</th><th>Товар каталога</th><th className="num">Цена за ед. без НДС</th><th>НДС</th></tr></thead>
        <tbody>{lines.map((l) => <tr key={l.position}>
          <td data-label="#">{l.position + 1}</td>
          <td data-label="Позиция">{l.name}</td>
          {cell(at(l.position, "qty"), qty(l.qty) + " " + (l.unit ?? ""))}
          <td data-label="Товар каталога">{l.offer_id ? (l.sku || "подобран") : <span className="muted">не подобран</span>}</td>
          {cell(at(l.position, "unit_price", "offer"), money(l.unit_price))}
          {cell(at(l.position, "vat_mode"), vatText(l))}
        </tr>)}</tbody>
      </table>
      <dl className="kv" style={{ marginTop: "var(--sp-3)" }}>
        <dt>Итого без НДС</dt><dd>{money(d.quote?.total_ex_vat)}</dd>
        <dt>Итого с НДС</dt><dd>{money(d.quote?.total_with_vat)}</dd>
        <dt>НМЦ</dt><dd>{money(d.nmc, d.currency)}</dd>
      </dl>
      {others.length > 0 && <ul style={{ paddingLeft: "1.2em" }}>{others.map((m, i) => <li key={i}>{m.label}</li>)}</ul>}
      {edits === null && <p className="error" role="alert">Введите число</p>}
      {failed && <p className="error" role="alert">{failed}</p>}
      <div className="actions">
        <button type="button" className="btn btn-primary" disabled={busy || !complete || others.length > 0} onClick={submit}>Сформировать КП</button>
        <button type="button" className="btn" disabled={busy} onClick={onClose}>Отмена</button>
      </div>
    </div>
  </div>;
}

const plural = (n) => n % 10 === 1 && n % 100 !== 11 ? "значения" : "значений";

// «Чего не хватает для КП»: a one-line «Не хватает N значений - заполнить» (opens the dialog) and the values that
// cannot be typed in (deadline, no items) as text.
export function KpChecklist({ missing, onOpen }) {
  const typed = onOpen ? missing.filter(fillable) : [];
  const rest = missing.filter((m) => !typed.includes(m));
  if (!missing.length) return null;
  return <div className="kp-missing" role="group" aria-label="Чего не хватает для КП">
    {typed.length > 0 && <p style={{ margin: "var(--sp-2) 0" }}>
      <button type="button" className="link-btn" onClick={onOpen}>Не хватает {typed.length} {plural(typed.length)} - заполнить</button>
    </p>}
    {rest.length > 0 && <>
      <h3 style={{ fontSize: "var(--fs-s)", margin: "var(--sp-2) 0" }}>Чего не хватает для КП</h3>
      <ul style={{ margin: 0, paddingLeft: "1.2em" }}>{rest.map((m, i) => <li key={i}>
        {m.editable && LINE_FIELDS.has(m.field)
          ? <a href={"#kp-" + m.field + "-" + m.position} onClick={(e) => { e.preventDefault(); goTo(m); }}>{m.label}</a>
          : <span>{m.label}</span>}
      </li>)}</ul>
    </>}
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
  if (needDraft) return { label: "Заполнить данные для КП", enabled: true, needDraft: true, hint: "Откроется окно: укажите недостающие значения, и КП будет сформировано" };
  // every missing value can be typed in: the button opens «Данные для КП»
  if (missing.length > 0 && missing.every(fillable)) return { label: again, enabled: true, hint: null, dialog: true };
  return { label: again, enabled: false, hint: "КП сейчас не сформировать: см. список ниже" };
}

export function Kp({ d, progress, busy, onBuild, onCreateDraft, onSaveAndBuild, readOnly = false }) {
  const [dialog, setDialog] = React.useState(false);
  const [wantDialog, setWantDialog] = React.useState(false);
  const opener = React.useRef(null);
  const close = React.useCallback(() => setDialog(false), []);
  const quote = d.quote;
  const pending = d.kp_status === "pending";
  const missing = d.kp_missing || [];
  const ready = d.kp_ready !== false; // an API without the checklist: as before
  const act = readOnly ? { label: "", enabled: false, hint: null } : kpAction({ quote, missing, ready, pending, busy });
  const showProgress = !readOnly && (pending || progress?.state === "queued" || progress?.state === "building");
  const canFill = Boolean(onSaveAndBuild) && missing.some(fillable);
  const open = (e) => { opener.current = e?.currentTarget ?? null; setDialog(true); };
  // no draft yet: create it now, then open the dialog as soon as its lines can be filled in
  React.useEffect(() => { if (wantDialog && canFill) { setWantDialog(false); setDialog(true); } }, [wantDialog, canFill]);
  const startDraft = async (e) => {
    opener.current = e?.currentTarget ?? null;
    if (onCreateDraft) { const fail = await onCreateDraft(); if (!fail) setWantDialog(true); } else onBuild();
  };
  const onClick = act.needDraft ? startDraft : act.dialog && canFill ? open : onBuild;
  return <Section title="КП" aside={!readOnly && <button className="btn btn-s" onClick={onClick} disabled={!act.enabled}
    title={act.hint || undefined}>{act.label}</button>}>
    {showProgress && <div role="status">
      <Chip kind="unknown">КП формируется</Chip>
      <KpProgress progress={progress} />
    </div>}
    {!pending && act.hint && <p className="muted">{act.hint}</p>}
    {!pending && quote?.refusal && <p role="alert" className="error">КП не выпущено. Причина: {quote.refusal}.</p>}
    {!pending && !readOnly && <KpChecklist missing={missing} onOpen={canFill ? open : null} />}
    {dialog && <KpDataDialog d={d} missing={missing} onClose={close} returnTo={opener}
      onSubmit={async (lines) => { const fail = await onSaveAndBuild(lines); if (!fail) setDialog(false); return fail; }} />}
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
