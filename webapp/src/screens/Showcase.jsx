import React from "react";
import { Link, NavLink, Outlet } from "react-router";
import { publicApi } from "../app/publicApi.js";
import { money } from "../app/format.js";
import { Chip, FitBadge, Loadable, StateChip, useLoad } from "../app/ui.jsx";
import { Deal } from "./Deal.jsx";
import "../app/public.css";

// «Идеальные заявки»: the read-only showcase of reference lots (raw.reference = true); behind the login (RequireLogin).

const KP = { ready: ["КП готово", "ok"], stale: ["КП устарело", "warn"], failed: ["КП не выпущено", "bad"], pending: ["КП формируется", "unknown"], none: ["КП нет", "unknown"] };

export function PublicShell() {
  return <div className="app">
    <header className="topbar">
      <Link to="/" className="wordmark">Робот маркетплейсов ПО</Link>
      <nav className="nav" aria-label="Разделы"><NavLink to="/ideal" end>Идеальные заявки</NavLink></nav>
      <Link className="btn btn-s btn-primary" to="/deals">Открыть рабочий продукт</Link>
    </header>
    <main className="page">
      <p className="showcase-note">
        Это прошедшие закупки, которые робот прогнал заново (режим «ретро»): каждая оценена так, будто пришла сегодня,
        на момент своей публикации. Страница только для просмотра.
      </p>
      <Outlet />
    </main>
  </div>;
}

function KpChip({ status }) {
  const [label, kind] = KP[status] || KP.none;
  return <Chip kind={kind}>{label}</Chip>;
}

export function ShowcaseList() {
  const state = useLoad(() => publicApi.deals(), []);
  return <>
    <div className="page-head"><h1>Идеальные заявки</h1></div>
    <Loadable state={state}>{(data) => {
      if (!data.items.length) return <div className="state">Эталонных заявок пока нет: их добавляют командой ретро-прогона.</div>;
      return <div className="showcase-list">{data.items.map((d) => <article key={d.id} className="card showcase-card">
        <div className="showcase-head">
          <FitBadge met={d.met} />
          <div>
            <Link to={"/ideal/" + d.id} className="title">{d.title}</Link>
            <div className="muted">
              <span>{d.customer_name ?? "не раскрыто"}</span> · <span>{d.platform_title}</span>
            </div>
          </div>
        </div>
        <p className="meta">
          <span>НМЦ <strong>{money(d.nmc, d.currency)}</strong></span>
          <KpChip status={d.kp_status} />
          {d.retro && <Chip kind="retro">ретро</Chip>}
        </p>
        <ul className="checks">{(d.criteria || []).map((c) => <li key={c.code}>
          <span className="code">{c.code}</span>
          <span className="check-title">{c.title}</span>
          <StateChip state={c.state} />
          <span className="why">{c.why}</span>
        </li>)}</ul>
      </article>)}</div>;
    }}</Loadable>
  </>;
}

export function ShowcaseDeal() {
  return <Deal readOnly load={publicApi.deal} back={["/ideal", "Идеальные заявки"]}
    notFound={<>Заявка не найдена. <Link to="/ideal">Все идеальные заявки</Link></>} />;
}
