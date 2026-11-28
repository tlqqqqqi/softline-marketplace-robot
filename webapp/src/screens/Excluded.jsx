import React from "react";
import { api } from "../app/api.js";
import { money, mskTime, sameText } from "../app/format.js";
import { Chip, ExtLink, Loadable, useLoad } from "../app/ui.jsx";

// «Вернуть в сделки» with the confirm step inline in the row (no window.confirm).
function RestoreButton({ lot, onRestored }) {
  const [step, setStep] = React.useState("idle"); // idle | confirm | busy
  const [error, setError] = React.useState(null);
  const restore = async () => {
    setStep("busy");
    setError(null);
    try {
      await api.restoreLot(lot.lot_id);
      onRestored(lot);
    } catch (e) {
      setError(e.message);
      setStep("idle");
    }
  };
  return <div className="restore">
    {step === "idle" && <button className="btn btn-s" onClick={() => setStep("confirm")}>Вернуть в сделки</button>}
    {step !== "idle" && <>
      <span className="muted">Вернуть лот в работу? Он пройдёт оценку заново, причина исключения останется на сделке.</span>
      <span className="actions">
        <button className="btn btn-s btn-primary" disabled={step === "busy"} onClick={restore}>Да, вернуть</button>
        <button className="btn btn-s" disabled={step === "busy"} onClick={() => setStep("idle")}>Отмена</button>
      </span>
    </>}
    {error && <p role="alert" className="error">Не удалось вернуть: {error}</p>}
  </div>;
}

export function Excluded() {
  const [category, setCategory] = React.useState(null); // null = all
  const [done, setDone] = React.useState(null);
  const state = useLoad(() => api.excluded(category), [category]);
  const onRestored = (lot) => { setDone(lot.title); state.reload(); };
  const cats = state.data?.categories || [];
  const all = cats.reduce((n, c) => n + c.count, 0);
  return <>
    <div className="page-head">
      <h1>Исключённые</h1>
      {all > 0 && <div className="seg seg-wrap" role="group" aria-label="Причина исключения">
        <button className={category === null ? "active" : ""} aria-pressed={category === null} onClick={() => setCategory(null)}>
          Все <span className="count">{all}</span>
        </button>
        {cats.filter((c) => c.count > 0 || c.key === category).map((c) =>
          <button key={c.key} className={category === c.key ? "active" : ""} aria-pressed={category === c.key} onClick={() => setCategory(c.key)}>
            {c.label} <span className="count">{c.count}</span>
          </button>)}
      </div>}
    </div>
    {done && <p role="status" className="state">«{done}» возвращена в сделки: появится в списке после повторной оценки.</p>}
    <Loadable state={state}>{(data) => !data.items.length
      ? <div className="state">{category ? "В этой категории исключённых лотов нет." : "Исключённых лотов нет: все собранные лоты прошли жёсткие фильтры."}</div>
      : <table className="table stack">
        <thead><tr><th>Лот</th><th>Причина</th><th className="num">НМЦ</th><th>Дедлайн</th><th>Площадка</th><th><span className="visually-hidden">Действие</span></th></tr></thead>
        <tbody>{data.items.map((x) => <tr key={x.lot_id}>
          <td data-label="Лот"><ExtLink href={x.url}>{x.title}</ExtLink></td>
          <td data-label="Причина"><span className="reason-cat" tabIndex={0}
            title={x.reason && !sameText(x.reason, x.category_label) ? x.reason : undefined}
            aria-label={x.reason ? `${x.category_label}: ${x.reason}` : x.category_label}>
            <Chip kind="bad">{x.category_label}</Chip></span></td>
          <td data-label="НМЦ" className="num">{money(x.nmc)}</td>
          <td data-label="Дедлайн">{mskTime(x.kp_deadline)}</td>
          <td data-label="Площадка">{x.platform_title || x.platform}</td>
          <td data-label=""><RestoreButton lot={x} onRestored={onRestored} /></td>
        </tr>)}</tbody>
      </table>}</Loadable>
  </>;
}
