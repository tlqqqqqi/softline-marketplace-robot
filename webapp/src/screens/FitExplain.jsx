import React from "react";
import { api } from "../app/api.js";

const MARK = { pass: ["+", "выполнено"], fail: ["−", "не выполнено"], unknown: ["?", "не раскрыто"] };

// Criteria and what passes each; titles match CRITERIA_TITLES in the backend.
export const CRITERIA = [
  ["C1", "Оплата", "предоплата или постоплата до 7 дней"],
  ["C2", "Формат договора", "по счёту или по шаблону поставщика"],
  ["C3", "Сложность ТЗ", "простое ТЗ: без интеграций, пилотов, доработок"],
  ["C4", "Время на подготовку", "до срока подачи КП хватает рабочих часов"],
  ["C5", "Есть в каталоге", "все позиции найдены в прайсе Softline"],
];

function fitClass(met) {
  if (met === null || met === undefined) return "fit fit-low";
  return met >= 5 ? "fit fit-5" : met === 4 ? "fit fit-4" : "fit fit-low";
}

// The x/5 badge as a button that opens the per-criterion breakdown of one deal.
export function FitPopover({ met, criteria }) {
  const [open, setOpen] = React.useState(false);
  const wrap = React.useRef(null);
  const btn = React.useRef(null);
  const id = React.useId();
  React.useEffect(() => {
    if (!open) return undefined;
    const onDown = (e) => { if (wrap.current && !wrap.current.contains(e.target)) setOpen(false); };
    const onKey = (e) => { if (e.key === "Escape") { setOpen(false); btn.current?.focus(); } };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => { document.removeEventListener("mousedown", onDown); document.removeEventListener("keydown", onKey); };
  }, [open]);
  const label = (met ?? "?") + "/5";
  const rows = criteria?.length ? criteria : CRITERIA.map(([code, title]) => ({ code, title, state: "unknown", why: "не раскрыто" }));
  return <span className="fit-pop-wrap" ref={wrap}>
    <button ref={btn} type="button" className={fitClass(met) + " fit-btn"} aria-expanded={open} aria-controls={id}
      aria-label={label + ": " + (met ?? "?") + " из 5 условий, показать разбор"} onClick={() => setOpen((v) => !v)}>{label}</button>
    {open && <div id={id} className="fit-pop" role="dialog" aria-label={(met ?? "?") + " из 5 условий выполнено"}>
      <div className="fit-pop-h">{met ?? "?"} из 5 условий выполнено</div>
      <ul>{rows.map((c) => {
        const [mark, word] = MARK[c.state] || MARK.unknown;
        return <li key={c.code}>
          <span className={"fit-dot " + c.state} title={word} aria-label={word}>{mark}</span>
          <div><div>{c.title}</div>{c.why && <div className="muted">{c.why}</div>}</div>
        </li>;
      })}</ul>
      <div className="fit-pop-foot muted">«?» — площадка не раскрыла; не считается ни за, ни против.</div>
    </div>}
  </span>;
}

const num = (v, digits) => Number(v).toLocaleString("ru-RU", { maximumFractionDigits: digits });

// «Как считаем» window: blurred backdrop, focus trap, Esc / × / backdrop close, focus returns to the opener.
export function HowWeScore({ onClose, returnTo }) {
  const box = React.useRef(null);
  const [settings, setSettings] = React.useState(null);
  React.useEffect(() => {
    let alive = true;
    api.settings().then((s) => { if (alive) setSettings(s); }).catch(() => {});
    return () => { alive = false; };
  }, []);
  React.useEffect(() => {
    const opener = returnTo?.current;
    box.current?.querySelector("button")?.focus();
    const onKey = (e) => {
      if (e.key === "Escape") { e.preventDefault(); onClose(); return; }
      if (e.key !== "Tab" || !box.current) return;
      const f = [...box.current.querySelectorAll("button, a[href], [tabindex]:not([tabindex='-1'])")];
      if (!f.length) return;
      const first = f[0], last = f[f.length - 1];
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    };
    document.addEventListener("keydown", onKey);
    return () => { document.removeEventListener("keydown", onKey); opener?.focus(); };
  }, [onClose, returnTo]);
  const w = settings?.weights;
  return <div className="modal-backdrop" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
    <div className="modal" role="dialog" aria-modal="true" aria-labelledby="how-title" ref={box}>
      <button type="button" className="modal-x" aria-label="Закрыть" onClick={onClose}>×</button>
      <h2 id="how-title">Как считаем x/5</h2>
      <div className="modal-cols">
        <div>
          <p>Робот проверяет каждый лот по пяти условиям, при которых Softline выгодно подать КП. Оценка — сколько условий выполнено.</p>
          <ul className="how-crits">{CRITERIA.map(([code, title, rule]) => <li key={code}><b>{title}</b><div className="muted">{rule}</div></li>)}</ul>
          <p className="muted">«?» — не раскрыто площадкой, не считается ни за, ни против.</p>
        </div>
        <div>
          <h3>Сначала жёсткие фильтры</h3>
          <p>Лот попадает в список, только если: это ПО; НМЦ до 1 млн ₽; нужно только КП, а не конкурс; закупка не только для МСП; успеваем подготовить КП.</p>
          <h3>Порядок в списке</h3>
          {w ? <div className="formula">приоритет = {num(w.criteria, 2)} × x/5 + {num(w.margin, 2)} × маржа + {num(w.urgency, 2)} × срочность</div>
            : <div className="formula muted">загрузка весов…</div>}
          <p>Маржа — от цены каталога{settings ? <> со скидкой вендора {num(settings.default_discount_pct, 2)}% по умолчанию (в настройках можно задать свою по вендору)</> : null}. Срочность растёт к сроку подачи КП.</p>
        </div>
      </div>
    </div>
  </div>;
}
