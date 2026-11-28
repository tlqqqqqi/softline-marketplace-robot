import { api } from "../app/api.js";
import { money, mskTime } from "../app/format.js";
import { Loadable, Section, useLoad } from "../app/ui.jsx";

const n = (v) => Number(v).toLocaleString("ru-RU").replace(/ /g, " ");

export function Stats() {
  const state = useLoad(() => api.stats(), []);
  return <>
    <div className="page-head"><h1>Статистика</h1></div>
    <Loadable state={state}>{(s) => {
      const f = s.funnel;
      const steps = [["Просмотрено", f.scanned], ["ПО", f.software], ["Прошли фильтры", f.qualified], ["5/5", f.five_of_five], ["КП", f.kp]];
      const max = Math.max(1, f.scanned);
      return <>
        <p className="muted">С {mskTime(s.since)} (МСК)</p>
        <Section title="Воронка">
          <ol className="funnel">{steps.map(([label, v]) => <li key={label}>
            <span className="funnel-label">{label}</span>
            <span className="funnel-bar"><span style={{ width: (v > 0 ? Math.max(2, (v / max) * 100) : 0) + "%" }} /></span>
            <span className="num">{n(v)}</span>
          </li>)}</ol>
        </Section>
        <Section title="По площадкам">
          <table className="table stack">
            <thead><tr><th>Площадка</th><th className="num">Запусков</th><th className="num">Найдено</th><th className="num">Новых</th><th className="num">Сделок</th><th>Последний успех</th></tr></thead>
            <tbody>{s.per_platform.map((p) => <tr key={p.platform}>
              <td data-label="Площадка">{p.title}</td>
              <td data-label="Запусков" className="num">{n(p.runs)}</td>
              <td data-label="Найдено" className="num">{n(p.found)}</td>
              <td data-label="Новых" className="num">{n(p.new)}</td>
              <td data-label="Сделок" className="num">{n(p.deals)}</td>
              <td data-label="Последний успех">{p.last_ok_at ? mskTime(p.last_ok_at) : "ещё не было"}</td>
            </tr>)}</tbody>
          </table>
        </Section>
        <Section title="Ценность">
          <dl className="kv">
            <dt>НМЦ подходящих сделок, без НДС</dt><dd>{money(s.value_nmc)}{s.value_nmc_vat_unknown > 0 && <span className="muted"> (без {n(s.value_nmc_vat_unknown)} с неизвестным НДС)</span>}</dd>
            <dt>Оценка маржи</dt><dd>{money(s.value_margin)}</dd>
            <dt>Вызовов LLM</dt><dd>{n(s.llm_calls)}</dd>
            <dt>Стоимость LLM</dt><dd>${Number(s.llm_cost_usd).toFixed(2)}</dd>
          </dl>
        </Section>
      </>;
    }}</Loadable>
  </>;
}
