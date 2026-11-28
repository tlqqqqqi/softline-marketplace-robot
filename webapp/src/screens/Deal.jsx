import React from "react";
import { Link, useLocation, useNavigate, useParams } from "react-router";
import { api, ApiError } from "../app/api.js";
import { UNKNOWN, countdown, money, mskTime, pct, prettyQuote, qty, sameText, urgency } from "../app/format.js";
import { Chip, ExtLink, FitBadge, Loadable, Section, StateChip, useLoad } from "../app/ui.jsx";
import { DealDocs } from "./DealDocs.jsx";
import { DismissDeal } from "./DismissDeal.jsx";
import { Kp } from "./DealKp.jsx";

// the external-link icon of «Открыть на площадке»
function ExtIcon() {
  return <svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true" style={{ marginLeft: "var(--sp-1)" }}>
    <path d="M7 1h4v4M11 1 5.5 6.5M9.5 7v3.5h-8v-8H5" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round" />
  </svg>;
}

// a price-on-request family has a placeholder article, not one to show
const shownSku = (sku) => (sku && !sku.startsWith("ON-REQUEST-") ? sku : null);

const SOURCE = { listing: "карточка в списке", card: "карточка лота", attachment: "документ", llm: "извлечено ИИ", manual: "вручную" };

// The quote is shown only when it adds something to the value next to it; otherwise just its source line.
export function Evidence({ ev, value }) {
  if (!ev) return null;
  const same = !ev.quote || sameText(ev.quote, value);
  return <blockquote className={"evidence" + (same ? " evidence-src" : "")}>
    {!same && <span>{prettyQuote(ev.quote)}</span>}
    <span className="muted">{same ? "" : " - "}{SOURCE[ev.source] || ev.source}{ev.captured_at ? ", " + mskTime(ev.captured_at) : ""}</span>
    {ev.url && <> <ExtLink href={ev.url}>Источник</ExtLink></>}
  </blockquote>;
}

// «Условия» show no source lines (the header links the platform once): a quote that adds to the value is its tooltip.
function quoteTip(ev, value) {
  return ev && ev.quote && !sameText(ev.quote, value) ? prettyQuote(ev.quote) : undefined;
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
        <dd title={quoteTip(d.evidence[k], v)}>{v ?? <span className="muted">{UNKNOWN}</span>}</dd>
      </React.Fragment>;
    })}
      <dt>Только МСП</dt><dd>{d.msp_only === null ? <span className="muted">{UNKNOWN}</span> : d.msp_only ? "да" : "нет"}</dd>
    </dl>
  </Section>;
}

function CheckList({ list, evidence = false }) {
  return <ul className="checks">{list.map((c) => <li key={c.code}>
    <span className="code">{c.code}</span>
    <span className="check-title">{c.title}</span>
    <StateChip state={c.state} />
    <span className="why">{c.why}</span>
    {evidence && <Evidence ev={c.evidence} value={c.why} />}
  </li>)}</ul>;
}

// Criteria C1-C5: code, title, one-line why and the chip; no source lines.
function Checks({ title, list }) {
  return <Section title={title}><CheckList list={list} /></Section>;
}

// «Фильтры: 5 из 5 пройдены» (or which failed / are unknown); «Подробнее» opens the H1-H5 list.
export function hardSummary(list) {
  const passed = list.filter((c) => c.state === "pass").length;
  const failed = list.filter((c) => c.state === "fail").map((c) => c.code + " " + c.title);
  const unknown = list.filter((c) => c.state !== "pass" && c.state !== "fail").map((c) => c.code);
  return [`Фильтры: ${passed} из ${list.length} пройдены`,
    failed.length ? "не пройден: " + failed.join(", ") : null,
    unknown.length ? "не раскрыто: " + unknown.join(", ") : null].filter(Boolean).join("; ");
}

function HardChecks({ list }) {
  const [open, setOpen] = React.useState(false);
  const id = React.useId();
  return <Section title="Жёсткие фильтры">
    <p style={{ margin: 0 }}>{hardSummary(list)}{" "}
      <button type="button" className="link-btn" aria-expanded={open} aria-controls={id} onClick={() => setOpen(!open)}>{open ? "Свернуть" : "Подробнее"}</button></p>
    <div id={id} hidden={!open}>{open && <CheckList list={list} evidence />}</div>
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

// Read-only cells of a quote line (the public showcase): the same columns, no inputs.
function lineStatic(line) {
  const vat = line.vat === null || line.vat === undefined ? UNKNOWN : Number(line.vat) === 0 ? "Без НДС" : pct(Number(line.vat) * 100);
  return { qty: qty(line.qty), price: money(line.unit_price), vat };
}

function Items({ d, drafts, setDrafts, onSave, canSave, readOnly = false }) {
  const lines = d.quote ? d.quote.lines : [];
  const lineFor = (item) => lines.find((l) => l.lot_item_id === item.id) || lines.find((l) => l.position === item.position);
  const used = new Set(d.items.map(lineFor).filter(Boolean).map((l) => l.position));
  const orphans = lines.filter((l) => !used.has(l.position)); // e.g. a line derived from the lot title
  const inputs = (line, n) => readOnly ? lineStatic(line) : lineInputs({
    line, n, draft: drafts[line.position] || {},
    setDraft: (patch) => setDrafts({ ...drafts, [line.position]: { ...(drafts[line.position] || {}), ...patch } }),
  });
  return <Section title="Позиции">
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
            {m.price_tier_out_of_band && <Chip>проверьте цену</Chip>}
          </> : <span className="not-found">не найдено в магазине</span>}</td>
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
          <td data-label="Предложение магазина">{line.sku ? <span>{shownSku(line.sku) ?? "цена по запросу"}</span> : <span className="not-found">не найдено в магазине</span>}</td>
          <td data-label="Уверенность" className="num">{UNKNOWN}</td>
          <td data-label="Цена за ед. без НДС" className="num">{f.price}</td>
          <td data-label="НДС">{f.vat}</td>
        </tr>;
      })}</tbody>
    </table>
    {!readOnly && d.quote && <div className="actions">
      <button className="btn btn-primary btn-s" onClick={onSave} disabled={!canSave}>Сохранить цены</button>
    </div>}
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

// POST /kp and price edits only queue a rebuild (kp_status "pending"): poll the deal until the worker is done,
// passing each poll's build progress to `setProgress`.
function usePollWhilePending(id, state, pollMs, limit, setErr, setProgress) {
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
        setProgress(fresh.kp_progress ?? null);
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

// readOnly (the public showcase «Идеальные заявки»): `load` reads the public API; no price edits, no КП build,
// no document read, no margin; `back` is the link above the title, `notFound` the text for a 404.
export function Deal({ pollMs = 3000, pollLimit = 40, readOnly = false, load = api.deal, back = ["/deals", "Сделки"], notFound }) {
  const { id } = useParams();
  const state = useLoad(() => load(id), [id]);
  const [drafts, setDrafts] = React.useState({});
  // the revision the draft was started on: a rebuild that loads a newer one meanwhile must not rebase it
  const [base, setBase] = React.useState(null);
  const editDrafts = (next) => {
    if (base == null) setBase(state.data?.quote?.revision ?? null);
    setDrafts(next);
  };
  const [busy, setBusy] = React.useState(false);
  const [err, setErr] = React.useState(null);
  const [progress, setProgress] = React.useState(null); // the latest poll's build progress
  usePollWhilePending(id, readOnly ? {} : state, pollMs, pollLimit, setErr, setProgress);

  // null on success, else the error text (also shown on the page)
  async function act(fn) {
    setBusy(true); setErr(null);
    try { await fn(); return null; }
    catch (e) {
      const msg = e instanceof ApiError && e.status === 409
        ? (e.body?.detail ? e.message + ". " : "КП уже изменено. ") + "Обновите страницу и проверьте цены заново"
        : "Не удалось выполнить. Попробуйте ещё раз";
      setErr(msg);
      return msg;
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
  // «Данные для КП»: save the missing values on the draft (the PATCH itself queues the build), or with nothing to
  // save request the build; the poll then refreshes the deal. Resolves to null or the error text for the dialog.
  const saveAndBuild = (lines) => act(async () => {
    if (lines.length) {
      const quote = await api.editPrices(id, lines, state.data?.quote?.revision);
      setProgress(null);
      state.setData({ ...state.data, quote, kp_status: "pending" });
      return;
    }
    const res = await api.buildKp(id);
    setProgress(null);
    state.setData({ ...state.data, kp_status: res?.kp_status || "pending" });
  });
  const location = useLocation();
  const backTo = back[0] === "/deals" && location.state?.from ? "/deals" + location.state.from : back[0];
  const navigate = useNavigate();
  // an archived deal has no detail page (the API answers 404): back to the list, its filters kept, with a note
  const dismissed = () => navigate(backTo, { state: { flash: "«" + (state.data?.title || "Сделка") + "» убрана в архив. Вернуть её можно из «Исключённых»." } });
  // «Создать черновик КП»: the draft is created right away, so the «Данные для КП» dialog has lines to fill in
  const createDraft = () => act(async () => {
    await api.createDraft(id);
    state.setData(await load(id));
  });
  const build = () => act(async () => {
    const res = await api.buildKp(id);
    setProgress(null);
    state.setData({ ...state.data, kp_status: res?.kp_status || "pending" });
  });

  return <Loadable state={state} notFound={notFound}>{(d) => <>
    <p><Link to={backTo} className="back-link" aria-label={"Назад: " + back[1]}><span aria-hidden="true">← </span>{back[1]}</Link></p>
    <div className="page-head deal-head">
      <FitBadge met={d.met} />
      <h1>{d.title}</h1>
    </div>
    <div className="meta">
      <span>{d.platform_title}</span>
      <span className={"t-" + urgency(d.hours_left)}>Дедлайн {mskTime(d.kp_deadline)} МСК, осталось {countdown(d.hours_left)}</span>
      <ExtLink href={d.url} className="btn btn-s btn-ext">Открыть на площадке <ExtIcon /></ExtLink>
      {!readOnly && <DismissDeal dealId={d.id} onDone={dismissed} />}
      {d.retro && <Chip kind="retro">ретро: прошедшая закупка, оценка на момент публикации</Chip>}
      {d.review_required && <Chip>нужна проверка менеджера</Chip>}
    </div>
    {err && <div role="alert" className="error">{err}</div>}
    <Items d={d} drafts={drafts} setDrafts={editDrafts} onSave={save} canSave={!busy && edits.length > 0} readOnly={readOnly} />
    <div className="grid">
      <div className="col">
        <Facts d={d} />
        <DealDocs dealId={d.id} initial={d.docs_read} links={d.docs} onDone={state.reload} readOnly={readOnly} />
      </div>
      <div className="col">
        <Kp d={d} progress={progress ?? d.kp_progress} busy={busy} onBuild={build} onCreateDraft={createDraft} onSaveAndBuild={saveAndBuild} readOnly={readOnly} />
        {!readOnly && <Margin m={d.margin_detail} />}
        <Checks title={d.met != null ? `Критерии ${d.met}/5` : "Критерии"} list={d.criteria} />
        <HardChecks list={d.hard_checks} />
      </div>
    </div>
  </>}</Loadable>;
}
