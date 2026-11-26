import React from "react";
import { api } from "../app/api.js";
import { Loadable, Section, useLoad } from "../app/ui.jsx";

export function Settings() {
  const state = useLoad(() => api.settings(), []);
  return <>
    <div className="page-head"><h1>Настройки</h1></div>
    <Loadable state={state}>{(s) => <Form initial={s} />}</Loadable>
  </>;
}

const normPct = (v) => String(v).replace(",", ".").trim();
const validPct = (v) => normPct(v) !== "" && Number.isFinite(Number(normPct(v))) && Number(normPct(v)) >= 0 && Number(normPct(v)) <= 100;

function Form({ initial }) {
  const [thr, setThr] = React.useState(initial.fit_threshold);
  const [disc, setDisc] = React.useState(initial.vendor_discounts || {});
  const [newName, setNewName] = React.useState("");
  const [newPct, setNewPct] = React.useState("");
  const [msg, setMsg] = React.useState(null);
  async function save(e) {
    e.preventDefault();
    setMsg(null);
    if (!Object.values(disc).every(validPct)) { setMsg("Скидка должна быть от 0 до 100%"); return; }
    const vendor_discounts = Object.fromEntries(Object.entries(disc).map(([k, v]) => [k, normPct(v)]));
    try { await api.saveSettings({ fit_threshold: Number(thr), vendor_discounts }); setMsg("Сохранено"); }
    catch { setMsg("Не удалось сохранить"); }
  }
  function add() {
    const name = newName.trim();
    if (!name) return;
    if (!validPct(newPct)) { setMsg("Скидка должна быть от 0 до 100%"); return; }
    setDisc({ ...disc, [name]: normPct(newPct) });
    setNewName(""); setNewPct(""); setMsg(null);
  }
  function remove(vendor) {
    const next = { ...disc };
    delete next[vendor];
    setDisc(next);
  }
  return <form onSubmit={save}>
    <Section title="Отбор">
      <label className="field">Порог соответствия
        <select value={thr} onChange={(e) => setThr(Number(e.target.value))}>{[5, 4, 3, 2, 1].map((v) => <option key={v} value={v}>{v}/5</option>)}</select>
      </label>
    </Section>
    <Section title="Скидки вендоров">
      {Object.keys(disc).map((v) => <div key={v} className="field-row">
        <label className="field field-row">Скидка {v}, %
          <input inputMode="decimal" value={disc[v]} onChange={(e) => setDisc({ ...disc, [v]: e.target.value })} />
        </label>
        <button type="button" className="btn btn-s" aria-label={"Удалить " + v} onClick={() => remove(v)}>Удалить</button>
      </div>)}
      <div className="field-row">
        <input aria-label="Новый вендор" placeholder="Вендор" value={newName} onChange={(e) => setNewName(e.target.value)} />
        <input aria-label="Скидка нового вендора, %" placeholder="%" inputMode="decimal" value={newPct} onChange={(e) => setNewPct(e.target.value)} />
        <button type="button" className="btn btn-s" onClick={add} disabled={!newName.trim()}>Добавить</button>
      </div>
    </Section>
    <div className="actions"><button className="btn btn-primary" type="submit">Сохранить</button>{msg && <span role="status">{msg}</span>}</div>
  </form>;
}
