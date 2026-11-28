import React from "react";
import { safeHref } from "./links.js";

// Loads data with fn(); reload() re-runs it. Errors other than 401 show an error state.
export function useLoad(fn, deps) {
  const [st, setSt] = React.useState({ loading: true, data: null, error: null });
  const run = React.useCallback(() => {
    let live = true;
    setSt((s) => ({ ...s, loading: true, error: null }));
    fn().then((data) => live && setSt({ loading: false, data, error: null }),
      (error) => live && setSt({ loading: false, data: null, error }));
    return () => { live = false; };
  }, deps); // eslint-disable-line react-hooks/exhaustive-deps
  React.useEffect(run, [run]);
  return { ...st, reload: run, setData: (data) => setSt((s) => ({ ...s, data: typeof data === "function" ? data(s.data) : data })) };
}

export function Loadable({ state, children, notFound }) {
  if (notFound && state.error?.status === 404) return <div className="state" role="alert">{notFound}</div>;
  if (state.error) return <div className="state" role="alert">Не удалось загрузить. <button className="btn" onClick={state.reload}>Повторить</button></div>;
  if (state.loading && !state.data) return <div className="state">Загрузка...</div>;
  return children(state.data);
}

export function FitBadge({ met }) {
  if (met === null || met === undefined) return <span className="fit fit-low">?/5</span>;
  const cls = met >= 5 ? "fit fit-5" : met === 4 ? "fit fit-4" : "fit fit-low";
  return <span className={cls}>{met}/5</span>;
}

const STATE = { pass: ["да", "ok"], fail: ["нет", "bad"], unknown: ["не раскрыто", "unknown"] };
export function StateChip({ state }) {
  const [label, cls] = STATE[state] || STATE.unknown;
  return <span className={"chip chip-" + cls}>{label}</span>;
}

export function Chip({ kind = "warn", children }) { return <span className={"chip chip-" + kind}>{children}</span>; }

export function Section({ title, children, aside }) {
  const id = React.useId();
  return <section className="card" aria-labelledby={id}>
    <div className="card-head"><h2 id={id}>{title}</h2>{aside}</div>
    {children}
  </section>;
}

// A link to an outside page; an unsafe or missing URL renders as plain text.
export function ExtLink({ href, children, className }) {
  const safe = safeHref(href);
  return safe ? <a href={safe} className={className} target="_blank" rel="noreferrer noopener">{children}</a> : <span>{children}</span>;
}
