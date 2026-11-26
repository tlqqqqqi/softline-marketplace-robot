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

function Form({ initial }) {
  const [thr, setThr] = React.useState(initial.fit_threshold);
  const [disc, setDisc] = React.useState(initial.vendor_discounts || {});
  const [msg, setMsg] = React.useState(null);
  async function save(e) {
    e.preventDefault();
    setMsg(null);
    try { await api.saveSettings({ fit_threshold: Number(thr), vendor_discounts: disc }); setMsg("Сохранено"); }
    catch { setMsg("Не удалось сохранить"); }
  }
  return <form onSubmit={save}>
    <Section title="Отбор">
      <label className="field">Порог соответствия
        <select value={thr} onChange={(e) => setThr(Number(e.target.value))}>{[5, 4, 3, 2, 1].map((v) => <option key={v} value={v}>{v}/5</option>)}</select>
      </label>
    </Section>
    <Section title="Скидки вендоров">
      {Object.keys(disc).map((v) => <label key={v} className="field field-row">Скидка {v}, %
        <input inputMode="decimal" value={disc[v]} onChange={(e) => setDisc({ ...disc, [v]: e.target.value })} />
      </label>)}
    </Section>
    <div className="actions"><button className="btn btn-primary" type="submit">Сохранить</button>{msg && <span role="status">{msg}</span>}</div>
  </form>;
}
