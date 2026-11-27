import React from "react";
import { api } from "../app/api.js";
import { Chip, Loadable, Section, useLoad } from "../app/ui.jsx";

export function Settings() {
  const state = useLoad(() => api.settings(), []);
  return <>
    <div className="page-head"><h1>Настройки</h1></div>
    <Loadable state={state}>{(s) => <Form initial={s} />}</Loadable>
  </>;
}

const normPct = (v) => String(v).replace(",", ".").trim();
// Report recipients: one address per line (commas and semicolons also split), blanks dropped, de-duplicated.
const MAX_RECIPIENTS = 10;
const EMAIL = /^[^@\s,;<>"']+@[^@\s,;<>"']+\.[^@\s,;<>"'.]{2,}$/;
const parseRecipients = (text) => {
  const seen = new Set();
  return text.split(/[\n,;]+/).map((s) => s.trim()).filter((s) => s && !seen.has(s.toLowerCase()) && seen.add(s.toLowerCase()));
};
const sameList = (a, b) => a.length === b.length && a.every((x, i) => x === b[i]);
// Notification settings (`notify`): defaults match the server's when the row is absent.
const NOTIFY_DEFAULTS = { min_fit: 4, telegram: true, email: true, quiet_start: null, quiet_end: null, days_off: [], urgent_always: true };
const THRESHOLDS = [[5, "5/5"], [4, "4/5 и выше"], [3, "3/5 и выше"]];
const DAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"];
const sameNotify = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const validPct = (v) => normPct(v) !== "" && Number.isFinite(Number(normPct(v))) && Number(normPct(v)) >= 0 && Number(normPct(v)) <= 100;

function Form({ initial }) {
  const [thr, setThr] = React.useState(initial.fit_threshold);
  const [disc, setDisc] = React.useState(initial.vendor_discounts || {});
  const [newName, setNewName] = React.useState("");
  const [newPct, setNewPct] = React.useState("");
  const [msg, setMsg] = React.useState(null);
  const [savedMail, setSavedMail] = React.useState(initial.mail_recipients || []);
  const [mailText, setMailText] = React.useState((initial.mail_recipients || []).join("\n"));
  const [testMsg, setTestMsg] = React.useState(null);
  const [testing, setTesting] = React.useState(false);
  const [savedNotify, setSavedNotify] = React.useState({ ...NOTIFY_DEFAULTS, ...(initial.notify || {}) });
  const [notify, setNotify] = React.useState(savedNotify);
  const notifyDirty = !sameNotify(notify, savedNotify);
  const mailList = parseRecipients(mailText);
  const mailDirty = !sameList(mailList, savedMail);
  async function save(e) {
    e.preventDefault();
    setMsg(null);
    if (!Object.values(disc).every(validPct)) { setMsg("Скидка должна быть от 0 до 100%"); return; }
    const bad = mailList.find((a) => !EMAIL.test(a));
    if (bad) { setMsg("Некорректный адрес: " + bad); return; }
    if (mailList.length > MAX_RECIPIENTS) { setMsg("Не больше " + MAX_RECIPIENTS + " получателей"); return; }
    if (!notify.quiet_start !== !notify.quiet_end) { setMsg("Укажите начало и конец тихих часов"); return; }
    const vendor_discounts = Object.fromEntries(Object.entries(disc).map(([k, v]) => [k, normPct(v)]));
    // recipients are sent only when edited: an unrelated save never pins the env list into the database
    // notification settings likewise only when edited
    const patch = { fit_threshold: Number(thr), vendor_discounts, ...(mailDirty ? { mail_recipients: mailList } : {}),
      ...(notifyDirty ? { notify } : {}) };
    try {
      const out = await api.saveSettings(patch);
      if (mailDirty) {
        const stored = (out && out.mail_recipients) || mailList;
        setSavedMail(stored);
        setMailText(stored.join("\n"));
      }
      if (notifyDirty) {
        const stored = { ...NOTIFY_DEFAULTS, ...((out && out.notify) || notify) };
        setSavedNotify(stored);
        setNotify(stored);
      }
      setMsg("Сохранено");
    } catch { setMsg("Не удалось сохранить"); }
  }
  async function sendTest() {
    setTestMsg(null);
    setTesting(true);
    try {
      const out = await api.testMail();
      setTestMsg("Тестовое письмо отправлено: " + out.sent_to.join(", "));
    } catch (err) {
      setTestMsg(err && err.body && typeof err.body.detail === "string" ? err.body.detail : "Не удалось отправить тестовое письмо");
    } finally { setTesting(false); }
  }
  function add() {
    const name = newName.trim();
    if (!name) return;
    if (!validPct(newPct)) { setMsg("Скидка должна быть от 0 до 100%"); return; }
    setDisc({ ...disc, [name]: normPct(newPct) });
    setNewName(""); setNewPct(""); setMsg(null);
  }
  function remove(vendor) {
    const next = { ...disc };
    delete next[vendor];
    setDisc(next);
  }
  return <form onSubmit={save}>
    <Section title="Отбор">
      <label className="field">Порог соответствия
        <select value={thr} onChange={(e) => setThr(Number(e.target.value))}>{[5, 4, 3, 2, 1].map((v) => <option key={v} value={v}>{v}/5</option>)}</select>
      </label>
    </Section>
    <Section title="Скидки вендоров">
      {Object.keys(disc).map((v) => <div key={v} className="field-row">
        <label className="field field-row">Скидка {v}, %
          <input inputMode="decimal" value={disc[v]} onChange={(e) => setDisc({ ...disc, [v]: e.target.value })} />
        </label>
        <button type="button" className="btn btn-s" aria-label={"Удалить " + v} onClick={() => remove(v)}>Удалить</button>
      </div>)}
      <div className="field-row">
        <input aria-label="Новый вендор" placeholder="Вендор" value={newName} onChange={(e) => setNewName(e.target.value)} />
        <input aria-label="Скидка нового вендора, %" placeholder="%" inputMode="decimal" value={newPct} onChange={(e) => setNewPct(e.target.value)} />
        <button type="button" className="btn btn-s" onClick={add} disabled={!newName.trim()}>Добавить</button>
      </div>
    </Section>
    <Notifications value={notify} onChange={setNotify} telegramConfigured={initial.telegram_configured !== false} />
    <Section title="Почта">
      <p className="muted">Ежедневный отчёт с Excel-выгрузкой и файлами КП. Отправитель: {initial.mail_from ? <b>{initial.mail_from}</b> : "не задан"}</p>
      {!initial.mail_configured && <p role="alert"><Chip kind="warn">Почта не настроена</Chip> <span className="muted">нужны ключ SMTP и адрес отправителя в настройках сервера</span></p>}
      <label className="field">Получатели отчёта
        <textarea rows={4} value={mailText} placeholder="manager@example.ru" onChange={(e) => setMailText(e.target.value)} />
      </label>
      <p className="muted">По одному адресу в строке, не больше {MAX_RECIPIENTS}. Пустой список выключает рассылку.</p>
      <div className="actions">
        <button type="button" className="btn" onClick={sendTest} disabled={testing || mailDirty || !initial.mail_configured || savedMail.length === 0}>Отправить тестовое письмо</button>
        {mailDirty && <span className="muted">Сохраните получателей, чтобы отправить тест</span>}
        {testMsg && <span role="status">{testMsg}</span>}
      </div>
    </Section>
    <div className="actions"><button className="btn btn-primary" type="submit">Сохранить</button>{msg && <span role="status">{msg}</span>}</div>
  </form>;
}

function Notifications({ value, onChange, telegramConfigured }) {
  const set = (patch) => onChange({ ...value, ...patch });
  const toggleDay = (d) => set({ days_off: value.days_off.includes(d) ? value.days_off.filter((x) => x !== d) : [...value.days_off, d].sort((a, b) => a - b) });
  return <Section title="Уведомления">
    <div className="field" role="radiogroup" aria-labelledby="notify-min-fit">
      <span id="notify-min-fit">Порог уведомлений</span>
      {THRESHOLDS.map(([v, label]) => <label key={v} className="check">
        <input type="radio" name="notify-min-fit" checked={value.min_fit === v} onChange={() => set({ min_fit: v })} />{label}
      </label>)}
    </div>
    <div className="field">
      <span>Каналы</span>
      <label className="check">
        <input type="checkbox" checked={telegramConfigured && value.telegram} disabled={!telegramConfigured} onChange={(e) => set({ telegram: e.target.checked })} />Telegram
      </label>
      {!telegramConfigured && <span><Chip kind="warn">не настроен</Chip> <span className="muted">нужны токен бота и чат в настройках сервера</span></span>}
      <label className="check">
        <input type="checkbox" checked={value.email} onChange={(e) => set({ email: e.target.checked })} />Ежедневное письмо
      </label>
    </div>
    <div className="field">
      <span>Тихие часы, МСК</span>
      <div className="quiet">
        <input type="time" aria-label="Тихие часы с" value={value.quiet_start || ""} onChange={(e) => set({ quiet_start: e.target.value || null })} />
        <span className="muted">до</span>
        <input type="time" aria-label="Тихие часы до" value={value.quiet_end || ""} onChange={(e) => set({ quiet_end: e.target.value || null })} />
      </div>
    </div>
    <div className="field">
      <span id="notify-days-off">Выходные дни</span>
      <div className="seg seg-wrap" role="group" aria-labelledby="notify-days-off">
        {DAYS.map((name, d) => {
          const on = value.days_off.includes(d);
          return <button key={d} type="button" className={on ? "active" : ""} aria-pressed={on} onClick={() => toggleDay(d)}>{name}</button>;
        })}
      </div>
    </div>
    <label className="check">
      <input type="checkbox" checked={value.urgent_always} onChange={(e) => set({ urgent_always: e.target.checked })} />Срочные (КП &lt; 24 ч) присылать всегда
    </label>
    <p className="muted">В тихие часы и выходные сообщения в Telegram не теряются: они придут, как только время станет рабочим. В выходные дни ежедневное письмо не отправляется.</p>
  </Section>;
}
