import React from "react";
import { NavLink, useNavigate, useParams } from "react-router";
import { api } from "../app/api.js";
import { Chip, Loadable, Section, useLoad } from "../app/ui.jsx";

// Settings: a section menu on the left, one panel on the right; the section lives in the URL (/settings/mail).
// Each panel saves only its own fields.
const SECTIONS = [
  ["selection", "Отбор и оценка"], ["vendors", "Скидки вендоров"], ["mail", "Почта"], ["telegram", "Telegram"], ["notify", "Уведомления"], ["account", "Аккаунт"],
];
const PANELS = { selection: Selection, vendors: Vendors, mail: Mail, telegram: TelegramChat, notify: Notify, account: Account };

export function Settings() {
  const { section } = useParams();
  const key = PANELS[section] ? section : "selection";
  const state = useLoad(() => api.settings(), []);
  const Panel = PANELS[key];
  return <>
    <div className="page-head"><h1>Настройки</h1></div>
    <div className="settings">
      <nav className="settings-nav" aria-label="Разделы настроек">
        {SECTIONS.map(([k, label]) => <NavLink key={k} to={"/settings/" + k} className={k === key ? "active" : ""}
          aria-current={k === key ? "page" : undefined}>{label}</NavLink>)}
      </nav>
      <div className="settings-panel">
        <Loadable state={state}>{(s) => <Panel key={key} initial={s} onSaved={(out) => state.setData({ ...s, ...(out || {}) })} />}</Loadable>
      </div>
    </div>
  </>;
}

const normPct = (v) => String(v).replace(",", ".").trim();
const validPct = (v) => normPct(v) !== "" && Number.isFinite(Number(normPct(v))) && Number(normPct(v)) >= 0 && Number(normPct(v)) <= 100;
const validWeight = (v) => normPct(v) !== "" && Number.isFinite(Number(normPct(v))) && Number(normPct(v)) >= 0 && Number(normPct(v)) <= 1;

// One save action for a panel: runs `build()` (a patch, or a string error, or null for nothing to save).
function useSave(onSaved) {
  const [msg, setMsg] = React.useState(null);
  const [busy, setBusy] = React.useState(false);
  async function run(patch, after) {
    setMsg(null);
    if (typeof patch === "string") { setMsg(patch); return false; }
    if (!patch) { setMsg("Нет изменений"); return false; }
    setBusy(true);
    try {
      const out = await api.saveSettings(patch);
      onSaved(out);
      if (after) after(out);
      setMsg("Сохранено");
      return true;
    } catch { setMsg("Не удалось сохранить"); return false; } finally { setBusy(false); }
  }
  return { msg, busy, run, setMsg };
}

function SaveBar({ s }) {
  return <div className="actions"><button className="btn btn-primary" type="submit" disabled={s.busy}>Сохранить</button>{s.msg && <span role="status">{s.msg}</span>}</div>;
}

const WEIGHTS = [["criteria", "Вес критериев", "0,5"], ["margin", "Вес маржи", "0,35"], ["urgency", "Вес срочности", "0,15"]];
const DEFAULT_WEIGHTS = { criteria: "0.5", margin: "0.35", urgency: "0.15" };

function Selection({ initial, onSaved }) {
  const [thr, setThr] = React.useState(initial.fit_threshold);
  const [savedThr, setSavedThr] = React.useState(initial.fit_threshold);
  const base = { ...DEFAULT_WEIGHTS, ...(initial.weights || {}) };
  const [savedW, setSavedW] = React.useState(Object.fromEntries(Object.entries(base).map(([k, v]) => [k, String(v)])));
  const [w, setW] = React.useState(savedW);
  const s = useSave(onSaved);
  function submit(e) {
    e.preventDefault();
    if (!Object.values(w).every(validWeight)) return s.run("Вес должен быть от 0 до 1");
    const weights = Object.fromEntries(WEIGHTS.map(([k]) => [k, normPct(w[k])]));
    const wDirty = WEIGHTS.some(([k]) => weights[k] !== normPct(savedW[k]));
    const patch = { ...(thr !== savedThr ? { fit_threshold: Number(thr) } : {}), ...(wDirty ? { weights } : {}) };
    return s.run(Object.keys(patch).length ? patch : null, () => { setSavedThr(thr); setSavedW(weights); setW(weights); });
  }
  return <form onSubmit={submit}>
    <Section title="Отбор и оценка">
      <label className="field">Порог соответствия
        <select value={thr} onChange={(e) => setThr(Number(e.target.value))}>{[5, 4, 3, 2, 1].map((v) => <option key={v} value={v}>{v}/5</option>)}</select>
      </label>
      <p className="muted">Сделки с числом выполненных критериев ниже порога не попадают в рабочий список.</p>
      {WEIGHTS.map(([k, label, ph]) => <label key={k} className="field field-row">{label}
        <input inputMode="decimal" placeholder={ph} value={w[k]} onChange={(e) => setW({ ...w, [k]: e.target.value })} />
      </label>)}
      <p className="muted">Веса рейтинга сделок, от 0 до 1, например 0,5 для критериев.</p>
    </Section>
    <SaveBar s={s} />
  </form>;
}

function Vendors({ initial, onSaved }) {
  const [saved, setSaved] = React.useState(initial.vendor_discounts || {});
  const [disc, setDisc] = React.useState(saved);
  const [newName, setNewName] = React.useState("");
  const [newPct, setNewPct] = React.useState("");
  const s = useSave(onSaved);
  const clean = (d) => Object.fromEntries(Object.entries(d).map(([k, v]) => [k, normPct(v)]));
  // add and remove are saved at once; the row changes only after the server accepts it
  // `changed`: the row just written (an added vendor, possibly one already listed): it shows the saved value
  async function persist(next, changed) {
    const ok = await s.run({ vendor_discounts: next });
    if (ok) {
      setSaved(next);
      // keep unsaved edits of the other rows
      setDisc(Object.fromEntries(Object.keys(next).map((k) => [k, k !== changed && k in disc ? disc[k] : next[k]])));
    }
    return ok;
  }
  async function add() {
    const name = newName.trim();
    if (!name) return;
    if (!validPct(newPct)) { s.setMsg("Скидка должна быть от 0 до 100%"); return; }
    if (await persist({ ...saved, [name]: normPct(newPct) }, name)) { setNewName(""); setNewPct(""); }
  }
  function remove(vendor) {
    const next = { ...saved };
    delete next[vendor];
    persist(next);
  }
  function submit(e) {
    e.preventDefault();
    if (!Object.values(disc).every(validPct)) return s.run("Скидка должна быть от 0 до 100%");
    const next = clean(disc);
    const dirty = JSON.stringify(next) !== JSON.stringify(clean(saved));
    return s.run(dirty ? { vendor_discounts: next } : null, () => setSaved(next));
  }
  return <form onSubmit={submit}>
    <Section title="Скидки вендоров">
      <p className="muted">Скидка от прайс-листа, по которой считается наша закупочная цена. Для вендоров вне списка действует скидка по умолчанию{initial.default_discount_pct != null ? " (" + String(initial.default_discount_pct).replace(".", ",") + "%)" : ""}.</p>
      {Object.keys(disc).length === 0 && <p className="muted">Отдельных скидок пока нет.</p>}
      {Object.keys(disc).map((v) => <div key={v} className="field-row vendor-row">
        <label className="field field-row">Скидка {v}, %
          <input inputMode="decimal" value={disc[v]} onChange={(e) => setDisc({ ...disc, [v]: e.target.value })} />
        </label>
        <button type="button" className="btn btn-s" aria-label={"Удалить " + v} disabled={s.busy} onClick={() => remove(v)}>Удалить</button>
      </div>)}
      <div className="field-row vendor-row vendor-new">
        <input aria-label="Новый вендор" placeholder="Kaspersky" value={newName} onChange={(e) => setNewName(e.target.value)} />
        <input aria-label="Скидка нового вендора, %" placeholder="12,7" inputMode="decimal" value={newPct} onChange={(e) => setNewPct(e.target.value)} />
        <button type="button" className="btn btn-s" onClick={add} disabled={!newName.trim() || s.busy}>Добавить</button>
      </div>
    </Section>
    <SaveBar s={s} />
  </form>;
}

// Report recipients: one address per line (commas and semicolons also split), blanks dropped, de-duplicated.
const MAX_RECIPIENTS = 10;
const EMAIL = /^[^@\s,;<>"']+@[^@\s,;<>"']+\.[^@\s,;<>"'.]{2,}$/;
const parseRecipients = (text) => {
  const seen = new Set();
  return text.split(/[\n,;]+/).map((x) => x.trim()).filter((x) => x && !seen.has(x.toLowerCase()) && seen.add(x.toLowerCase()));
};
const sameList = (a, b) => a.length === b.length && a.every((x, i) => x === b[i]);

function Mail({ initial, onSaved }) {
  const [savedMail, setSavedMail] = React.useState(initial.mail_recipients || []);
  const [mailText, setMailText] = React.useState((initial.mail_recipients || []).join("\n"));
  const [testMsg, setTestMsg] = React.useState(null);
  const [testing, setTesting] = React.useState(false);
  const s = useSave(onSaved);
  const mailList = parseRecipients(mailText);
  const mailDirty = !sameList(mailList, savedMail);
  function submit(e) {
    e.preventDefault();
    const bad = mailList.find((a) => !EMAIL.test(a));
    if (bad) return s.run("Некорректный адрес: " + bad);
    if (mailList.length > MAX_RECIPIENTS) return s.run("Не больше " + MAX_RECIPIENTS + " получателей");
    // recipients are sent only when edited: an unrelated save never pins the env list into the database
    return s.run(mailDirty ? { mail_recipients: mailList } : null, (out) => {
      const stored = (out && out.mail_recipients) || mailList;
      setSavedMail(stored);
      setMailText(stored.join("\n"));
    });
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
  return <form onSubmit={submit}>
    <Section title="Почта">
      <p className="muted">Отчёт с Excel-выгрузкой и файлами КП. Отправитель: {initial.mail_from ? <b>{initial.mail_from}</b> : "не задан"}</p>
      {!initial.mail_configured && <p role="alert"><Chip kind="warn">Почта не настроена</Chip> <span className="muted">нужны ключ SMTP и адрес отправителя в настройках сервера</span></p>}
      <label className="field">Получатели отчёта
        <textarea rows={4} value={mailText} placeholder={"zakupki@company.ru\nsales@company.ru"} onChange={(e) => setMailText(e.target.value)} />
      </label>
      <p className="muted">По одному адресу в строке, не больше {MAX_RECIPIENTS}. Пустой список выключает рассылку.</p>
      <div className="actions">
        <button type="button" className="btn" onClick={sendTest} disabled={testing || mailDirty || !initial.mail_configured || savedMail.length === 0}>Отправить тестовое письмо</button>
        {mailDirty && <span className="muted">Сохраните получателей, чтобы отправить тест</span>}
        {testMsg && <span role="status">{testMsg}</span>}
      </div>
    </Section>
    <SaveBar s={s} />
  </form>;
}

// The Telegram chat the bot writes to: saved here, it wins over the server's TELEGRAM_CHAT_ID; empty = the server's.
const CHAT_ID = /^(-?\d{5,20}|@[A-Za-z][A-Za-z0-9_]{4,31})$/;
function TelegramChat({ initial, onSaved }) {
  const [saved, setSaved] = React.useState(initial.telegram_chat_id || "");
  const [chat, setChat] = React.useState(saved);
  const [testMsg, setTestMsg] = React.useState(null);
  const [testing, setTesting] = React.useState(false);
  const [bot, setBot] = React.useState("");
  React.useEffect(() => { api.telegramBot().then((b) => setBot((b && b.username) || "")).catch(() => {}); }, []);
  const s = useSave(onSaved);
  const dirty = chat.trim() !== saved;
  function submit(e) {
    e.preventDefault();
    const v = chat.trim();
    if (v && !CHAT_ID.test(v)) return s.run("ID чата: число (например -1001234567890) или @имя_канала");
    return s.run(dirty ? { telegram_chat_id: v } : null, (out) => {
      const stored = (out && out.telegram_chat_id) || v;
      setSaved(stored); setChat(stored);
    });
  }
  async function sendTest() {
    setTestMsg(null);
    setTesting(true);
    try {
      const out = await api.testTelegram();
      setTestMsg("Тестовое сообщение отправлено в чат " + out.chat_id);
    } catch (err) {
      setTestMsg(err && err.body && typeof err.body.detail === "string" ? err.body.detail : "Не удалось отправить тестовое сообщение");
    } finally { setTesting(false); }
  }
  return <form onSubmit={submit}>
    <Section title="Чат Telegram">
      <label className="field">ID чата или канала
        <input value={chat} placeholder="-1001234567890" onChange={(e) => setChat(e.target.value)} />
      </label>
      <div className="muted hint">
        <p>Как подключить группу:</p>
        <ol>
          <li>Создайте группу в Telegram и добавьте в неё бота {bot ? <b>@{bot}</b> : "робота (того, что присылает уведомления)"}. Для канала сделайте бота администратором.</li>
          <li>Напишите в группе любое сообщение.</li>
          <li>Узнайте ID группы: откройте группу в web.telegram.org, число в адресе после «#» и есть ID (у групп оно начинается с -100), или перешлите сообщение из группы боту @getidsbot.</li>
          <li>Вставьте ID сюда, нажмите «Сохранить», затем «Отправить тестовое сообщение».</li>
        </ol>
        <p>Если Telegram превратит группу в супергруппу, её ID сменится: введите новый и проверьте снова. Пустое поле - бот пишет в чат из настроек сервера.</p>
      </div>
      <div className="actions">
        <button type="button" className="btn" onClick={sendTest} disabled={testing || dirty}>Отправить тестовое сообщение</button>
        {dirty && <span className="muted">Сохраните ID, чтобы отправить тест</span>}
        {testMsg && <span role="status">{testMsg}</span>}
      </div>
    </Section>
    <SaveBar s={s} />
  </form>;
}

// Notification settings (`notify`): defaults match the server's when the row is absent.
const COHORT_DEFAULTS = { mode: "daily", every_hours: 4, times: ["09:00"] };
const INSTANT_DEFAULTS = { telegram: true, email: false };
const REPORT_DEFAULTS = { telegram: false, email: true };
const NOTIFY_DEFAULTS = { min_fit: 4, telegram: true, email: true, quiet_start: null, quiet_end: null, days_off: [], urgent_always: true, cohort: COHORT_DEFAULTS,
  instant: INSTANT_DEFAULTS, report: REPORT_DEFAULTS };
// Which channel carries which kind: rows = kinds, columns = channels. The master switches (`telegram`, `email`) are
// neither shown nor sent: a box shows what is sent (master not false AND the stored cell); the server turns a channel's
// master on when a cell of it is saved, so with the master off every cell of that channel is sent explicitly.
const KINDS = [["instant", "Новая сделка сразу (с КП)"], ["report", "Сводка по расписанию (Excel и КП)"]];
const CHANNELS = [["telegram", "Telegram"], ["email", "Почта"]];
const THRESHOLDS = [[5, "5/5"], [4, "4/5 и выше"], [3, "3/5 и выше"]];
const DAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"];
const MAX_TIMES = 6;
const HHMM = /^([01]\d|2[0-3]):[0-5]\d$/;
function withDefaults(n) {
  const v = { ...NOTIFY_DEFAULTS, ...(n || {}), cohort: { ...COHORT_DEFAULTS, ...((n && n.cohort) || {}) } };
  const box = (kind, defaults) => Object.fromEntries(CHANNELS.map(([ch]) => [ch, v[ch] !== false && Boolean({ ...defaults, ...((n && n[kind]) || {}) }[ch])]));
  return { ...v, instant: box("instant", INSTANT_DEFAULTS), report: box("report", REPORT_DEFAULTS) };
}
const MASTERS = new Set(CHANNELS.map(([ch]) => ch));

function Notify({ initial, onSaved }) {
  const [saved, setSaved] = React.useState(withDefaults(initial.notify));
  const [value, setValue] = React.useState(saved);
  const [hours, setHours] = React.useState(String(saved.cohort.every_hours));
  const s = useSave(onSaved);
  const telegramConfigured = initial.telegram_configured !== false;
  const set = (patch) => setValue({ ...value, ...patch });
  const setCohort = (patch) => set({ cohort: { ...value.cohort, ...patch } });
  const setBox = (kind, ch, on) => setValue({ ...value, [kind]: { ...value[kind], [ch]: on } });
  const toggleDay = (d) => set({ days_off: value.days_off.includes(d) ? value.days_off.filter((x) => x !== d) : [...value.days_off, d].sort((a, b) => a - b) });
  function submit(e) {
    e.preventDefault();
    if (!value.quiet_start !== !value.quiet_end) return s.run("Укажите начало и конец тихих часов");
    let cohort = value.cohort;
    if (cohort.mode === "every") {
      const n = Number(hours);
      if (!Number.isInteger(n) || n < 1 || n > 24) return s.run("Интервал рассылки: от 1 до 24 часов");
      cohort = { ...cohort, every_hours: n };
    }
    if (cohort.mode === "times") {
      const times = cohort.times.filter(Boolean);
      if (!times.length) return s.run("Укажите хотя бы одно время рассылки");
      if (!times.every((t) => HHMM.test(t))) return s.run("Время рассылки в формате ЧЧ:ММ");
      cohort = { ...cohort, times: [...new Set(times)].sort() };
    }
    const next = { ...value, cohort };
    // only the edited fields are sent; of the channel matrix, only the edited cells (merged per cell on the server)
    const changed = (a, b) => JSON.stringify(a) !== JSON.stringify(b);
    // a channel whose master is off gets all its cells sent: saving a cell turns the master on server-side
    const touched = new Set(KINDS.flatMap(([k]) => CHANNELS.map(([c]) => c).filter((c) => next[k][c] !== saved[k][c])));
    const sendCell = (k, c) => next[k][c] !== saved[k][c] || (touched.has(c) && saved[c] === false);
    const cells = (k) => Object.fromEntries(CHANNELS.map(([c]) => c).filter((c) => sendCell(k, c)).map((c) => [c, next[k][c]]));
    const patch = Object.fromEntries(Object.keys(next).filter((k) => !MASTERS.has(k))
      .map((k) => [k, k === "instant" || k === "report" ? cells(k) : next[k]])
      .filter(([k, v]) => (k === "instant" || k === "report" ? Object.keys(v).length > 0 : changed(v, saved[k]))));
    return s.run(Object.keys(patch).length ? { notify: patch } : null, (out) => {
      const stored = withDefaults((out && out.notify) || next);
      setSaved(stored); setValue(stored); setHours(String(stored.cohort.every_hours));
    });
  }
  const c = value.cohort;
  return <form onSubmit={submit}>
    <Section title="Уведомления">
      <div className="field" role="radiogroup" aria-labelledby="notify-min-fit">
        <span id="notify-min-fit">Порог уведомлений</span>
        {THRESHOLDS.map(([v, label]) => <label key={v} className="check">
          <input type="radio" name="notify-min-fit" checked={value.min_fit === v} onChange={() => set({ min_fit: v })} />{label}
        </label>)}
      </div>
      <div className="field">
        <span id="notify-channels">Что и куда присылать</span>
        <table className="channels" aria-labelledby="notify-channels">
          <thead><tr><th scope="col"><span className="sr-only">Сообщение</span></th>{CHANNELS.map(([ch, name]) => <th key={ch} scope="col">{name}</th>)}</tr></thead>
          <tbody>{KINDS.map(([kind, label]) => <tr key={kind}>
            <th scope="row">{label}</th>
            {CHANNELS.map(([ch, name]) => {
              const off = ch === "telegram" && !telegramConfigured;
              return <td key={ch}><input type="checkbox" aria-label={`${label}: ${name}`} checked={!off && value[kind][ch]} disabled={off} onChange={(e) => setBox(kind, ch, e.target.checked)} /></td>;
            })}
          </tr>)}</tbody>
        </table>
        {!telegramConfigured && <span><Chip kind="warn">не настроен</Chip> <span className="muted">Telegram: нужны токен бота и чат в настройках сервера</span></span>}
      </div>
      <div className="field" role="radiogroup" aria-labelledby="notify-cohort">
        <span id="notify-cohort">Расписание сводки</span>
        <label className="check"><input type="radio" name="notify-cohort" checked={c.mode === "daily"} onChange={() => setCohort({ mode: "daily" })} />Раз в день в 09:00</label>
        <label className="check"><input type="radio" name="notify-cohort" checked={c.mode === "every"} onChange={() => setCohort({ mode: "every" })} />Каждые N часов</label>
        {c.mode === "every" && <label className="field field-row sub">Интервал, часов
          <input inputMode="numeric" placeholder="4" value={hours} onChange={(e) => setHours(e.target.value)} />
        </label>}
        <label className="check"><input type="radio" name="notify-cohort" checked={c.mode === "times"} onChange={() => setCohort({ mode: "times", times: c.times.length ? c.times : ["09:00"] })} />В заданное время</label>
        {c.mode === "times" && <div className="sub times">
          {c.times.map((t, i) => <span key={i} className="quiet">
            <input type="time" aria-label={"Время рассылки " + (i + 1)} value={t} onChange={(e) => setCohort({ times: c.times.map((x, j) => (j === i ? e.target.value : x)) })} />
            {c.times.length > 1 && <button type="button" className="btn btn-s" aria-label={"Убрать время " + (i + 1)} onClick={() => setCohort({ times: c.times.filter((_, j) => j !== i) })}>Убрать</button>}
          </span>)}
          <button type="button" className="btn btn-s" disabled={c.times.length >= MAX_TIMES} onClick={() => setCohort({ times: [...c.times, ""] })}>Добавить время</button>
          <span className="muted">Не больше {MAX_TIMES} раз в день, время МСК.</span>
        </div>}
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
      <p className="muted">Сводка уходит по расписанию выше в отмеченные каналы. В тихие часы и выходные сообщения о новых сделках не теряются: они придут, как только время станет рабочим. В выходные дни ежедневная сводка не отправляется.</p>
    </Section>
    <SaveBar s={s} />
  </form>;
}

function Account() {
  const me = useLoad(() => api.me(), []);
  const navigate = useNavigate();
  const [err, setErr] = React.useState(null);
  async function logout() {
    setErr(null);
    try { await api.logout(); navigate("/login", { replace: true }); } catch { setErr("Не удалось выйти"); }
  }
  return <Section title="Аккаунт">
    <dl className="kv"><dt>Логин</dt><dd>{me.data ? me.data.login : <span className="muted">загрузка</span>}</dd></dl>
    <p className="muted">Логин и пароль задаются в настройках сервера.</p>
    <div className="actions"><button type="button" className="btn" onClick={logout}>Выйти</button>{err && <span role="alert">{err}</span>}</div>
  </Section>;
}
