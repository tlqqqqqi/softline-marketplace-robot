import React from "react";
import { Link, useParams } from "react-router";
import { api } from "../app/api.js";
import { UNKNOWN, countdown, kb, money, mskTime, pct, qty, urgency } from "../app/format.js";
import { Chip, FitBadge, Loadable, Section, StateChip, useLoad } from "../app/ui.jsx";

const SOURCE = { listing: "карточка в списке", card: "карточка лота", attachment: "документ", llm: "извлечено ИИ", manual: "вручную" };

function Evidence({ ev }) {
  if (!ev) return null;
  return <blockquote className="evidence">
    <span>{ev.quote}</span>
    <span className="muted"> - {SOURCE[ev.source] || ev.source}{ev.captured_at ? ", " + mskTime(ev.captured_at) : ""}</span>
    {ev.url && <> <a href={ev.url} target="_blank" rel="noreferrer">Источник</a></>}
  </blockquote>;
}

const FACTS = [
  ["customer_name", "Заказчик"], ["customer_inn", "ИНН"], ["region", "Регион"], ["procedure_type", "Процедура"],
  ["nmc", "НМЦ"], ["payment_text", "Оплата"], ["contract_text", "Договор"], ["requirements_text", "Требования"],
  ["delivery_text", "Поставка"], ["kp_validity_text", "Срок действия КП"],
];

function Facts({ d }) {
  return <Section title="Условия">
    <dl className="kv">{FACTS.map(([k, label]) => {
      let v = d[k];
      if (k === "nmc") v = d.nmc === null ? null : money(d.nmc, d.currency) + (d.nmc_with_vat === true ? " с НДС" : d.nmc_with_vat === false ? " без НДС" : "");
      return <React.Fragment key={k}>
        <dt>{label}</dt>
        <dd>{v ?? <span className="muted">{UNKNOWN}</span>}<Evidence ev={d.evidence[k]} /></dd>
      </React.Fragment>;
    })}
      <dt>Только МСП</dt><dd>{d.msp_only === null ? <span className="muted">{UNKNOWN}</span> : d.msp_only ? "да" : "нет"}</dd>
      <dt>Документы</dt><dd>{d.docs.length ? d.docs.map((x) => <div key={x.url}><a href={x.url} target="_blank" rel="noreferrer">{x.name}</a></div>) : <span className="muted">нет</span>}</dd>
    </dl>
  </Section>;
}

function Checks({ title, list }) {
  return <Section title={title}>
    <ul className="checks">{list.map((c) => <li key={c.code}>
      <span className="code">{c.code}</span>
      <span className="check-title">{c.title}</span>
      <StateChip state={c.state} />
      <span className="why">{c.why}</span>
      <Evidence ev={c.evidence} />
    </li>)}</ul>
  </Section>;
}

function Items({ d, prices, setPrices, onSave, saving }) {
  const lines = d.quote ? d.quote.lines : [];
  const lineFor = (item) => lines.find((l) => l.lot_item_id === item.id) || lines.find((l) => l.position === item.position);
  return <Section title="Позиции" aside={d.quote && <button className="btn btn-primary btn-s" onClick={onSave} disabled={saving}>Сохранить цены</button>}>
    <table className="table stack">
      <thead><tr><th>#</th><th>Запрошено</th><th className="num">Кол-во</th><th>Предложение магазина</th><th className="num">Уверенность</th><th className="num">Цена за ед.</th></tr></thead>
      <tbody>{d.items.map((it) => {
        const m = it.match;
        const line = lineFor(it);
        return <tr key={it.id}>
          <td data-label="#">{it.position + 1}</td>
          <td data-label="Запрошено">{it.name}{it.okpd2 && <div className="muted">ОКПД2 {it.okpd2}</div>}</td>
          <td data-label="Кол-во" className="num">{qty(it.qty)} {it.unit ?? ""}</td>
          <td data-label="Предложение магазина">{m && m.offer_id ? <>
            {m.url ? <a href={m.url} target="_blank" rel="noreferrer">{m.catalog_name}</a> : m.catalog_name}
            <div className="muted"><span>{m.sku}</span> · {m.vendor ?? ""} · {money(m.price)}</div>
            {m.reason && <div className="muted">{m.reason}</div>}
            {m.needs_check && <Chip>проверить</Chip>}
          </> : <Chip kind="bad">не найдено в магазине</Chip>}</td>
          <td data-label="Уверенность" className="num">{m ? Math.round(m.confidence * 100) + "%" : UNKNOWN}</td>
          <td data-label="Цена за ед." className="num">{line
            ? <input className="price" inputMode="decimal" aria-label={"Цена за единицу, позиция " + (it.position + 1)}
              value={prices[line.position] ?? line.unit_price} onChange={(e) => setPrices({ ...prices, [line.position]: e.target.value })} />
            : money(m && m.price)}</td>
        </tr>;
      })}</tbody>
    </table>
  </Section>;
}

function Margin({ m }) {
  const est = m.is_estimate && <Chip kind="unknown">оценка</Chip>;
  return <Section title="Маржа" aside={<span className="muted">без НДС</span>}>
    <dl className="kv">
      <dt>Предложение по ценам магазина</dt><dd>{money(m.offer_ex_vat)}</dd>
      <dt>Скидка вендора</dt><dd>{pct(m.discount_pct)}</dd>
      <dt>Себестоимость</dt><dd>{money(m.cost_ex_vat)}</dd>
      <dt>Маржа</dt><dd>{money(m.margin)} ({pct(m.margin_pct)}) {est}</dd>
      <dt>НМЦ без НДС</dt><dd>{money(m.nmc_ex_vat)}</dd>
      <dt>Запас до НМЦ</dt><dd>{money(m.headroom)} {est}</dd>
    </dl>
  </Section>;
}

const QSTATUS = { draft: "черновик", issued: "выпущено", stale: "устарело", superseded: "заменено" };

function Kp({ quote, onBuild, busy }) {
  return <Section title="КП" aside={<button className="btn btn-s" onClick={onBuild} disabled={busy}>{quote ? "Пересобрать КП" : "Сформировать КП"}</button>}>
    {!quote ? <p className="muted">КП ещё не сформировано.</p> : <>
      <p>Ревизия {quote.revision} · {QSTATUS[quote.status]} · {quote.source === "auto" ? "автоматически" : "менеджер"} · {mskTime(quote.created_at)}</p>
      <dl className="kv">
        <dt>Итого без НДС</dt><dd>{money(quote.total_ex_vat)}</dd>
        <dt>НДС</dt><dd>{money(quote.vat_total)}</dd>
        <dt>Итого с НДС</dt><dd>{money(quote.total_with_vat)}</dd>
        <dt>Действует до</dt><dd>{quote.valid_until ? quote.valid_until.split("-").reverse().join(".") : UNKNOWN}</dd>
      </dl>
      <div className="actions">{quote.files.map((f) => <a key={f.url} className="btn" href={f.url} download>Скачать {f.kind.toUpperCase()} ({kb(f.size_bytes)})</a>)}</div>
    </>}
  </Section>;
}

export function Deal() {
  const { id } = useParams();
  const state = useLoad(() => api.deal(id), [id]);
  const [prices, setPrices] = React.useState({});
  const [busy, setBusy] = React.useState(false);
  const [err, setErr] = React.useState(null);

  async function act(fn) {
    setBusy(true); setErr(null);
    try { const quote = await fn(); state.setData({ ...state.data, quote, kp_status: "ready" }); setPrices({}); }
    catch { setErr("Не удалось выполнить. Попробуйте ещё раз"); }
    finally { setBusy(false); }
  }
  const save = () => act(() => api.editPrices(id, state.data.quote.lines
    .filter((l) => prices[l.position] !== undefined)
    .map((l) => ({ position: l.position, unit_price: String(prices[l.position]).replace(",", ".").trim() }))));

  return <Loadable state={state}>{(d) => <>
    <p><Link to="/">Сделки</Link></p>
    <div className="page-head deal-head">
      <FitBadge met={d.met} />
      <h1>{d.title}</h1>
    </div>
    <p className="meta">
      <span>{d.platform_title}</span>
      <span className={"t-" + urgency(d.hours_left)}>Дедлайн {mskTime(d.kp_deadline)} МСК, осталось {countdown(d.hours_left)}</span>
      <a href={d.url} target="_blank" rel="noreferrer">Открыть на площадке</a>
      {d.review_required && <Chip>нужна проверка менеджера</Chip>}
    </p>
    {d.reason && <p className="reason">{d.reason}</p>}
    {err && <div role="alert" className="error">{err}</div>}
    <div className="grid">
      <div className="col">
        <Facts d={d} />
        <Checks title="Критерии 5/5" list={d.criteria} />
        <Checks title="Жёсткие фильтры" list={d.hard_checks} />
      </div>
      <div className="col">
        <Kp quote={d.quote} busy={busy} onBuild={() => act(() => api.buildKp(id))} />
        <Margin m={d.margin_detail} />
      </div>
    </div>
    <Items d={d} prices={prices} setPrices={setPrices} onSave={save} saving={busy} />
  </>}</Loadable>;
}
