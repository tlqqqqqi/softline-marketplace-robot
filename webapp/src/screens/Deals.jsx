import React from "react";
import { Link } from "react-router";
import { api } from "../app/api.js";
import { countdown, money, urgency } from "../app/format.js";
import { Chip, FitBadge, Loadable, useLoad } from "../app/ui.jsx";

const FILTERS = [[5, "5/5"], [4, "от 4/5"], [3, "от 3/5"], [0, "все"]];

export function Deals() {
  const [minFit, setMinFit] = React.useState(null); // null = server default threshold
  const [q, setQ] = React.useState("");
  const state = useLoad(() => api.deals(minFit === null ? undefined : minFit), [minFit]);
  return <>
    <div className="page-head">
      <h1>Сделки</h1>
      <div className="seg" role="group" aria-label="Соответствие">
        {FILTERS.map(([v, label]) => {
          const active = (minFit ?? state.data?.min_fit) === v;
          return <button key={v} className={active ? "active" : ""} aria-pressed={active} onClick={() => setMinFit(v)}>{label}</button>;
        })}
      </div>
      <input type="search" className="search" placeholder="Поиск по названию, заказчику" value={q} onChange={(e) => setQ(e.target.value)} />
    </div>
    <Loadable state={state}>{(data) => {
      const needle = q.trim().toLowerCase();
      const items = data.items.filter((d) => !needle || [d.title, d.customer_name, d.region, d.platform_title].join(" ").toLowerCase().includes(needle));
      if (!items.length) return <div className="state">{needle ? "Ничего не найдено. Измените запрос." : "Подходящих сделок нет. Ослабьте фильтр соответствия."}</div>;
      return <table className="table stack">
        <thead><tr><th>Соотв.</th><th>Сделка</th><th className="num">НМЦ</th><th>До дедлайна</th><th>Причина</th><th>Площадка</th><th className="num">Маржа</th></tr></thead>
        <tbody>{items.map((d) => <tr key={d.id}>
          <td data-label="Соотв."><FitBadge met={d.met} /></td>
          <td data-label="Сделка">
            <Link to={"/deals/" + d.id} className="title">{d.title}</Link>
            <div className="muted"><span>{d.customer_name ?? "не раскрыто"}</span>{d.region && <span> · {d.region}</span>}</div>
            {d.retro && <Chip kind="retro">ретро</Chip>}
            {d.review_required && <Chip>проверить</Chip>}
          </td>
          <td data-label="НМЦ" className="num">{money(d.nmc, d.currency)}</td>
          <td data-label="До дедлайна" className={"t-" + urgency(d.hours_left)}>{countdown(d.hours_left)}</td>
          <td data-label="Причина" className="reason">{d.reason ?? "не раскрыто"}</td>
          <td data-label="Площадка">{d.platform_title}</td>
          <td data-label="Маржа" className="num">{money(d.margin)}</td>
        </tr>)}</tbody>
      </table>;
    }}</Loadable>
  </>;
}
