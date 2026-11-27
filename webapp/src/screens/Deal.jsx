import React from "react";
import { Link, useParams } from "react-router";
import { api, ApiError } from "../app/api.js";
import { UNKNOWN, countdown, kb, money, mskTime, pct, qty, urgency } from "../app/format.js";
import { Chip, ExtLink, FitBadge, Loadable, Section, StateChip, useLoad } from "../app/ui.jsx";

// a price-on-request family has a placeholder article, not one to show
const shownSku = (sku) => (sku && !sku.startsWith("ON-REQUEST-") ? sku : null);

const SOURCE = { listing: "карточка в списке", card: "карточка лота", attachment: "документ", llm: "извлечено ИИ", manual: "вручную" };

function Evidence({ ev }) {
  if (!ev) return null;
  return <blockquote className="evidence">
    <span>{ev.quote}</span>
    <span className="muted"> - {SOURCE[ev.source] || ev.source}{ev.captured_at ? ", " + mskTime(ev.captured_at) : ""}</span>
    {ev.url && <> <ExtLink href={ev.url}>Источник</ExtLink></>}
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
      <dt>Документы</dt><dd>{d.docs.length ? d.docs.map((x) => <div key={x.url}><ExtLink href={x.url}>{x.name}</ExtLink></div>) : <span className="muted">нет</span>}</dd>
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

// VAT choices a manager can set on a line (the API's vat_rate): the standard rate or «Без НДС».
const VAT_OPTIONS = [["0.22", "22%"], ["exempt", "Без НДС"]];

function vatKey(vat) {
  if (vat === null || vat === undefined) return "";
  const n = Number(vat);
  if (n === 0) return "exempt";
  if (n === 0.22) return "0.22";
  return "cur";
}

function lineInputs({ line, n, draft, setDraft }) {
  const cur = vatKey(line.vat);
  const vat = draft.vat_rate ?? cur;
  return {
    qty: <input className="price qty" inputMode="decimal" aria-label={"Количество, позиция " + n}
      value={draft.qty ?? (Number(line.qty) > 0 ? String(Number(line.qty)) : "")} placeholder="кол-во"
      onChange={(e) => setDraft({ qty: e.target.value })} />,
    price: <input className="price" inputMode="decimal" aria-label={"Цена за единицу, позиция " + n}
      value={draft.unit_price ?? line.unit_price} onChange={(e) => setDraft({ unit_price: e.target.value })} />,
    vat: <select className="price vat" aria-label={"НДС, позиция " + n} value={vat}
      onChange={(e) => setDraft({ vat_rate: e.target.value })}>
      {cur === "" && <option value="" disabled>не определён</option>}
      {cur === "cur" && <option value="cur" disabled>{pct(Number(line.vat) * 100)}</option>}
      {VAT_OPTIONS.map(([v, label]) => <option key={v} value={v}>{label}</option>)}
    </select>,
  };
}

function Items({ d, drafts, setDrafts, onSave, canSave }) {
  const lines = d.quote ? d.quote.lines : [];
  const lineFor = (item) => lines.find((l) => l.lot_item_id === item.id) || lines.find((l) => l.position === item.position);
  const used = new Set(d.items.map(lineFor).filter(Boolean).map((l) => l.position));
  const orphans = lines.filter((l) => !used.has(l.position)); // e.g. a line derived from the lot title
  const inputs = (line, n) => lineInputs({
    line, n, draft: drafts[line.position] || {},
    setDraft: (patch) => setDrafts({ ...drafts, [line.position]: { ...(drafts[line.position] || {}), ...patch } }),
  });
  return <Section title="Позиции" aside={d.quote && <button className="btn btn-primary btn-s" onClick={onSave} disabled={!canSave}>Сохранить цены</button>}>
    <table className="table stack">
      <thead><tr><th>#</th><th>Запрошено</th><th className="num">Кол-во</th><th>Предложение магазина</th><th className="num">Уверенность</th><th className="num">Цена за ед. без НДС</th><th>НДС</th></tr></thead>
      <tbody>{d.items.map((it) => {
        const m = it.match;
        const line = lineFor(it);
        const f = line && inputs(line, it.position + 1);
        return <tr key={it.id}>
          <td data-label="#">{it.position + 1}</td>
          <td data-label="Запрошено">{it.name}{it.okpd2 && <div className="muted">ОКПД2 {it.okpd2}</div>}</td>
          <td data-label="Кол-во" className="num">{f ? f.qty : qty(it.qty)} {it.unit ?? ""}</td>
          <td data-label="Предложение магазина">{m && m.offer_id ? <>
            <ExtLink href={m.url}>{m.catalog_name}</ExtLink>
            <div className="muted">{shownSku(m.sku) && <><span>{m.sku}</span> · </>}{m.vendor ?? ""} · {money(m.price)}</div>
            {m.reason && <div className="muted">{m.reason}</div>}
            {m.needs_check && <Chip>проверить</Chip>}
          </> : <Chip kind="bad">не найдено в магазине</Chip>}</td>
          <td data-label="Уверенность" className="num">{m ? Math.round(m.confidence * 100) + "%" : UNKNOWN}</td>
          <td data-label="Цена за ед. без НДС" className="num">{f ? f.price : money(m && m.price)}</td>
          <td data-label="НДС">{f ? f.vat : UNKNOWN}</td>
        </tr>;
      })}{orphans.map((line) => {
        const f = inputs(line, line.position + 1);
        return <tr key={"line-" + line.position}>
          <td data-label="#">{line.position + 1}</td>
          <td data-label="Запрошено">{line.name}<div className="muted">из названия закупки</div></td>
          <td data-label="Кол-во" className="num">{f.qty} {line.unit ?? ""}</td>
          <td data-label="Предложение магазина">{line.sku ? <span>{shownSku(line.sku) ?? "цена по запросу"}</span> : <Chip kind="bad">не найдено в магазине</Chip>}</td>
          <td data-label="Уверенность" className="num">{UNKNOWN}</td>
          <td data-label="Цена за ед. без НДС" className="num">{f.price}</td>
          <td data-label="НДС">{f.vat}</td>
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
      <dt>Маржа</dt><dd>{money(m.margin)}{m.margin_pct != null && <> ({pct(m.margin_pct)})</>} {est}</dd>
      <dt>НМЦ без НДС</dt><dd>{money(m.nmc_ex_vat)}</dd>
      <dt>Запас до НМЦ</dt><dd>{money(m.headroom)} {est}</dd>
    </dl>
  </Section>;
}

const QSTATUS = { draft: "черновик", issued: "выпущено", stale: "устарело", superseded: "заменено" };

function Kp({ quote, pending, onBuild, busy }) {
  return <Section title="КП" aside={<button className="btn btn-s" onClick={onBuild} disabled={busy || pending}>{quote ? "Пересобрать КП" : "Сформировать КП"}</button>}>
    {pending && <p role="status"><Chip kind="unknown">КП формируется</Chip></p>}
    {!pending && quote?.refusal && <p role="alert" className="error">КП не выпущено: {quote.refusal}.
      Заполните количество, цену и НДС в позициях ниже и нажмите «Пересобрать КП».</p>}
    {!quote ? !pending && <p className="muted">КП ещё не сформировано.</p> : <>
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

const normNum = (v) => String(v).replace(",", ".").replace(/\s/g, "");
const validNum = (v, min0) => v !== "" && Number.isFinite(Number(v)) && (min0 ? Number(v) > 0 : Number(v) >= 0);

// Lines the manager actually changed, with only the changed fields (price ex VAT, qty > 0, VAT rate).
// null when a typed value is invalid (nothing is sent then).
function lineEdits(quote, drafts) {
  if (!quote) return [];
  const out = [];
  for (const l of quote.lines) {
    const dr = drafts[l.position];
    if (!dr) continue;
    const e = { position: l.position };
    if (dr.unit_price !== undefined) {
      const v = normNum(dr.unit_price);
      if (!validNum(v, false)) return null;
      const unpriced = l.override_price == null && Number(l.line_total) === 0; // "0.00" is a placeholder
      if (unpriced || Number(v) !== Number(l.unit_price)) e.unit_price = v;
    }
    if (dr.qty !== undefined) {
      const v = normNum(dr.qty);
      if (!validNum(v, true)) return null;
      if (Number(v) !== Number(l.qty)) e.qty = v;
    }
    if (dr.vat_rate !== undefined && dr.vat_rate !== vatKey(l.vat) && VAT_OPTIONS.some(([k]) => k === dr.vat_rate)) {
      e.vat_rate = dr.vat_rate;
    }
    if (Object.keys(e).length > 1) out.push(e);
  }
  return out;
}

// POST /kp and price edits only queue a rebuild (kp_status "pending"): poll the deal until the worker is done.
function usePollWhilePending(id, state, pollMs, limit, setErr) {
  const pending = state.data?.kp_status === "pending";
  const setData = state.setData;
  React.useEffect(() => {
    if (!pending) return undefined;
    let live = true, tries = 0, timer;
    const step = async () => {
      tries += 1;
      try {
        const fresh = await api.deal(id);
        if (!live) return;
        if (fresh.kp_status !== "pending") {
          setData(fresh);
          if (fresh.kp_status === "failed" && !fresh.quote?.refusal) setErr("Не удалось сформировать КП. Попробуйте ещё раз");
          return;
        }
      } catch { if (!live) return; }
      if (tries >= limit) { setErr("КП ещё формируется. Обновите страницу позже"); return; }
      timer = setTimeout(step, pollMs);
    };
    timer = setTimeout(step, pollMs);
    return () => { live = false; clearTimeout(timer); };
  }, [pending, id, pollMs, limit]); // eslint-disable-line react-hooks/exhaustive-deps
}

export function Deal({ pollMs = 3000, pollLimit = 40 }) {
  const { id } = useParams();
  const state = useLoad(() => api.deal(id), [id]);
  const [drafts, setDrafts] = React.useState({});
  // the revision the draft was started on: a rebuild that loads a newer one meanwhile must not rebase it
  const [base, setBase] = React.useState(null);
  const editDrafts = (next) => {
    if (base == null) setBase(state.data?.quote?.revision ?? null);
    setDrafts(next);
  };
  const [busy, setBusy] = React.useState(false);
  const [err, setErr] = React.useState(null);
  usePollWhilePending(id, state, pollMs, pollLimit, setErr);

  async function act(fn) {
    setBusy(true); setErr(null);
    try { await fn(); }
    catch (e) {
      setErr(e instanceof ApiError && e.status === 409
        ? (e.body?.detail ? e.message + ". " : "КП уже изменено. ") + "Обновите страницу и проверьте цены заново"
        : "Не удалось выполнить. Попробуйте ещё раз");
    }
    finally { setBusy(false); }
  }
  const edits = lineEdits(state.data?.quote, drafts) || [];
  const save = () => edits.length && act(async () => {
    const quote = await api.editPrices(id, edits, base ?? state.data?.quote?.revision);
    state.setData({ ...state.data, quote, kp_status: "pending" });
    setDrafts({});
    setBase(null);
  });
  const build = () => act(async () => {
    const res = await api.buildKp(id);
    state.setData({ ...state.data, kp_status: res?.kp_status || "pending" });
  });

  return <Loadable state={state}>{(d) => <>
    <p><Link to="/">Сделки</Link></p>
    <div className="page-head deal-head">
      <FitBadge met={d.met} />
      <h1>{d.title}</h1>
    </div>
    <p className="meta">
      <span>{d.platform_title}</span>
      <span className={"t-" + urgency(d.hours_left)}>Дедлайн {mskTime(d.kp_deadline)} МСК, осталось {countdown(d.hours_left)}</span>
      <ExtLink href={d.url}>Открыть на площадке</ExtLink>
      {d.retro && <Chip kind="retro">ретро: прошедшая закупка, оценка на момент публикации</Chip>}
      {d.review_required && <Chip>нужна проверка менеджера</Chip>}
    </p>
    {d.reason && <p className="reason">{d.reason}</p>}
    {err && <div role="alert" className="error">{err}</div>}
    <div className="grid">
      <div className="col">
        <Facts d={d} />
        <Checks title={d.met != null ? `Критерии ${d.met}/5` : "Критерии"} list={d.criteria} />
        <Checks title="Жёсткие фильтры" list={d.hard_checks} />
      </div>
      <div className="col">
        <Kp quote={d.quote} pending={d.kp_status === "pending"} busy={busy} onBuild={build} />
        <Margin m={d.margin_detail} />
      </div>
    </div>
    <Items d={d} drafts={drafts} setDrafts={editDrafts} onSave={save} canSave={!busy && edits.length > 0} />
  </>}</Loadable>;
}
