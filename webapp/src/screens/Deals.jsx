import React from "react";
import { Link, useLocation, useSearchParams } from "react-router";
import { api } from "../app/api.js";
import { countdown, money, urgency } from "../app/format.js";
import { Chip, Loadable, useLoad } from "../app/ui.jsx";
import { DismissDeal } from "./DismissDeal.jsx";
import { FitPopover, HowWeScore } from "./FitExplain.jsx";

const SCORES = [5, 4, 3, 2, 1, 0];
const DEFAULT_FIT = [5, 4, 3];

function parseFit(raw) {
  if (raw === null) return DEFAULT_FIT;
  return SCORES.filter((v) => raw.split(",").includes(String(v)));
}

export function Deals() {
  const [params, setParams] = useSearchParams();
  const location = useLocation(); // state.flash: a confirmation from the deal page (archived)
  const fit = parseFit(params.get("fit"));
  const fitKey = fit.join(",");
  const toggle = (v) => {
    const next = fit.includes(v) ? fit.filter((x) => x !== v) : SCORES.filter((x) => x === v || fit.includes(x));
    const p = new URLSearchParams(params);
    p.set("fit", next.join(","));
    setParams(p, { replace: true });
  };
  const [q, setQ] = React.useState("");
  const [howOpen, setHowOpen] = React.useState(false);
  const moreRef = React.useRef(null);
  const closeHow = React.useCallback(() => setHowOpen(false), []);
  const state = useLoad(() => fitKey ? api.deals(fitKey) : Promise.resolve({ items: [], total: 0 }), [fitKey]);
  return <>
    <div className="page-head">
      <h1>Сделки</h1>
      <div className="seg" role="group" aria-label="Соответствие">
        {SCORES.map((v) => {
          const active = fit.includes(v);
          return <button key={v} type="button" className={active ? "active" : ""} aria-pressed={active} onClick={() => toggle(v)}>{v}/5</button>;
        })}
      </div>
      <input type="search" className="search" aria-label="Поиск по названию, заказчику" placeholder="Поиск по названию, заказчику" value={q} onChange={(e) => setQ(e.target.value)} />
    </div>
    <p className="muted fit-legend">x/5 — сколько из 5 условий Softline выполнено: оплата, договор, ТЗ, время на КП, есть в каталоге. Нажмите на число, чтобы увидеть разбор.{" "}
      <button ref={moreRef} type="button" className="link-btn" onClick={() => setHowOpen(true)}>Подробнее</button></p>
    {howOpen && <HowWeScore onClose={closeHow} returnTo={moreRef} />}
    {typeof location.state?.flash === "string" && <p role="status" className="state">{location.state.flash}</p>}
    <Loadable state={state}>{(data) => {
      const needle = q.trim().toLowerCase();
      const items = data.items.filter((d) => !needle || [d.title, d.customer_name, d.region, d.platform_title].join(" ").toLowerCase().includes(needle));
      if (!items.length) return <div className="state">{needle ? "Ничего не найдено. Измените запрос." : (fitKey ? "Подходящих сделок нет. Отметьте другие оценки соответствия." : "Отметьте хотя бы одну оценку соответствия.")}</div>;
      return <table className="table stack">
        <thead><tr><th>Соотв.</th><th>Сделка</th><th className="num">НМЦ</th><th>До дедлайна</th><th>Причина</th><th>Площадка</th><th className="num">Маржа</th><th><span className="visually-hidden">Действие</span></th></tr></thead>
        <tbody>{items.map((d) => <tr key={d.id}>
          <td data-label="Соотв."><FitPopover met={d.met} criteria={d.criteria} /></td>
          <td data-label="Сделка">
            <Link to={"/deals/" + d.id} state={{ from: "?" + params.toString() }} className="title">{d.title}</Link>
            <div className="muted"><span>{d.customer_name ?? "не раскрыто"}</span>{d.region && <span> · {d.region}</span>}</div>
            {d.retro && <Chip kind="retro">ретро</Chip>}
            {d.review_required && <Chip>проверить</Chip>}
          </td>
          <td data-label="НМЦ" className="num">{money(d.nmc, d.currency)}</td>
          <td data-label="До дедлайна" className={"t-" + urgency(d.hours_left)}>{countdown(d.hours_left)}</td>
          <td data-label="Причина" className="reason">{d.reason ?? "не раскрыто"}</td>
          <td data-label="Площадка">{d.platform_title}</td>
          <td data-label="Маржа" className="num">{money(d.margin)}</td>
          <td data-label="" className="row-action">
            <DismissDeal dealId={d.id} onDone={() => state.setData((cur) => ({ ...cur, items: cur.items.filter((x) => x.id !== d.id), total: cur.total - 1 }))} />
          </td>
        </tr>)}</tbody>
      </table>;
    }}</Loadable>
  </>;
}
