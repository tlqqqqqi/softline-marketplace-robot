import { api } from "../app/api.js";
import { mskTime } from "../app/format.js";
import { Chip, Loadable, useLoad } from "../app/ui.jsx";

const RUN = { running: ["идёт", "unknown"], ok: ["ок", "ok"], partial: ["частично", "warn"], failed: ["ошибка", "bad"] };

export function Platforms() {
  const state = useLoad(() => api.platforms(), []);
  return <>
    <div className="page-head"><h1>Площадки</h1></div>
    <Loadable state={state}>{(list) => <table className="table stack">
      <thead><tr><th>Площадка</th><th>Статус</th><th>Последний запуск</th><th className="num">Найдено</th><th className="num">Ошибок</th><th className="num">Лотов всего / за 24 ч</th><th>Причина</th></tr></thead>
      <tbody>{list.map((p) => {
        const r = p.last_run;
        const [label, kind] = !p.enabled ? ["выключена", "unknown"] : r ? RUN[r.status] : ["не запускалась", "unknown"];
        return <tr key={p.name}>
          <td data-label="Площадка">{p.title}<div className="muted">{p.transport}</div></td>
          <td data-label="Статус"><Chip kind={kind}>{label}</Chip></td>
          <td data-label="Последний запуск">{p.last_run_at ? mskTime(p.last_run_at) : "ещё не запускалась"}</td>
          <td data-label="Найдено" className="num">{r ? r.found : "—"}</td>
          <td data-label="Ошибок" className="num">{r ? r.errors : "—"}</td>
          <td data-label="Лотов всего / за 24 ч" className="num">{p.lots_total} / {p.lots_24h}</td>
          <td data-label="Причина">{p.last_error ?? ""}</td>
        </tr>;
      })}</tbody>
    </table>}</Loadable>
  </>;
}
