import React from "react";
import { EXPORT_URL } from "./api.js";

const SCORES = [5, 4, 3, 2, 1, 0];
const SHEETS = [["top", "Топ"], ["all", "Все подходящие"], ["excluded", "Исключённые"], ["platforms", "Площадки"]];

/** URL of the Excel export for the chosen scores and sheets (sheet order fixed), optionally for given deal ids. */
export function exportUrl(fit, sheets, ids) {
  const q = new URLSearchParams();
  q.set("fit", SCORES.filter((s) => fit.includes(s)).join(","));
  q.set("sheets", SHEETS.map(([k]) => k).filter((k) => sheets.includes(k)).join(","));
  if (ids && ids.length) q.set("ids", ids.join(","));
  return `${EXPORT_URL}?${q.toString()}`;
}

function toggle(list, v) {
  return list.includes(v) ? list.filter((x) => x !== v) : [...list, v];
}

export function ExportDialog({ onClose }) {
  const [fit, setFit] = React.useState([5, 4, 3]);
  const [sheets, setSheets] = React.useState(SHEETS.map(([k]) => k));
  const ready = fit.length > 0 && sheets.length > 0;
  return <div role="dialog" aria-label="Выгрузка в Excel" className="export-dialog"
    style={{ position: "absolute", right: 0, top: "calc(100% + 8px)", zIndex: 20, background: "var(--surface, #fff)",
      border: "1px solid var(--border, #ccc)", borderRadius: 8, padding: 16, minWidth: 240,
      boxShadow: "0 4px 16px rgba(0,0,0,.15)" }}>
    <fieldset style={{ border: 0, padding: 0, margin: "0 0 12px" }}>
      <legend><b>Соответствие</b></legend>
      {SCORES.map((s) => <label key={s} style={{ display: "inline-block", marginRight: 10 }}>
        <input type="checkbox" checked={fit.includes(s)} onChange={() => setFit(toggle(fit, s))} />{s}/5
      </label>)}
    </fieldset>
    <fieldset style={{ border: 0, padding: 0, margin: "0 0 12px" }}>
      <legend><b>Листы</b></legend>
      {SHEETS.map(([k, label]) => <label key={k} style={{ display: "block" }}>
        <input type="checkbox" checked={sheets.includes(k)} onChange={() => setSheets(toggle(sheets, k))} />{label}
      </label>)}
    </fieldset>
    <div style={{ display: "flex", gap: 8 }}>
      {ready
        ? <a className="btn btn-s" href={exportUrl(fit, sheets)} onClick={onClose}>Скачать</a>
        : <span className="btn btn-s" aria-disabled="true">Скачать</span>}
      <button type="button" className="btn btn-s" onClick={onClose}>Отмена</button>
    </div>
  </div>;
}
