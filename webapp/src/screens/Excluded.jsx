import { api } from "../app/api.js";
import { money, mskTime } from "../app/format.js";
import { Loadable, useLoad } from "../app/ui.jsx";

export function Excluded() {
  const state = useLoad(() => api.excluded(), []);
  return <>
    <div className="page-head"><h1>Исключённые</h1></div>
    <Loadable state={state}>{(data) => !data.items.length
      ? <div className="state">Исключённых лотов нет: все собранные лоты прошли жёсткие фильтры.</div>
      : <table className="table stack">
        <thead><tr><th>Лот</th><th>Причина</th><th className="num">НМЦ</th><th>Дедлайн</th><th>Площадка</th></tr></thead>
        <tbody>{data.items.map((x) => <tr key={x.lot_id}>
          <td data-label="Лот"><a href={x.url} target="_blank" rel="noreferrer">{x.title}</a></td>
          <td data-label="Причина">{x.reason}</td>
          <td data-label="НМЦ" className="num">{money(x.nmc)}</td>
          <td data-label="Дедлайн">{mskTime(x.kp_deadline)}</td>
          <td data-label="Площадка">{x.platform}</td>
        </tr>)}</tbody>
      </table>}</Loadable>
  </>;
}
