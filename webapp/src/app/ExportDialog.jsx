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
  React.useEffect(() => {
    const onKey = (e) => { if (e.key === "Escape") onClose(); };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [onClose]);
  return <div role="dialog" aria-label="Выгрузка в Excel" className="export-dialog">
    <fieldset>
      <legend>Соответствие</legend>
      <div className="export-scores">{SCORES.map((s) => <label key={s} className="check">
        <input type="checkbox" checked={fit.includes(s)} onChange={() => setFit(toggle(fit, s))} />{s}/5
      </label>)}</div>
    </fieldset>
    <fieldset>
      <legend>Листы</legend>
      {SHEETS.map(([k, label]) => <label key={k} className="check">
        <input type="checkbox" checked={sheets.includes(k)} onChange={() => setSheets(toggle(sheets, k))} />{label}
      </label>)}
    </fieldset>
    {!ready && <p className="muted">Отметьте хотя бы одну оценку и один лист.</p>}
    <div className="actions">
      {ready
        ? <a className="btn btn-s btn-primary" href={exportUrl(fit, sheets)} onClick={onClose}>Скачать</a>
        : <span className="btn btn-s" aria-disabled="true">Скачать</span>}
      <button type="button" className="btn btn-s" onClick={onClose}>Отмена</button>
    </div>
  </div>;
}
