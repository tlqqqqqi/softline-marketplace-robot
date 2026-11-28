import React from "react";
import { api } from "../app/api.js";

// The API's DismissIn.reason keys, in the order the select shows them.
const REASONS = [["not_ours", "Не наш профиль"], ["no_time", "Не успеваем"], ["unprofitable", "Невыгодно"], ["other", "Другое"]];

// «Убрать в архив»: the inline confirm asks for a reason (+ an optional note) and moves the deal to «Исключённые»
// under «Убрано вручную». `onDone(DismissOut)` after the API answered.
export function DismissDeal({ dealId, onDone }) {
  const [step, setStep] = React.useState("idle"); // idle | ask | busy
  const [reason, setReason] = React.useState(REASONS[0][0]);
  const [note, setNote] = React.useState("");
  const [error, setError] = React.useState(null);
  const ids = React.useId();
  const submit = async (e) => {
    e.preventDefault();
    setStep("busy");
    setError(null);
    try {
      const body = note.trim() ? { reason, note: note.trim() } : { reason };
      const res = await api.dismissDeal(dealId, body);
      setStep("idle");
      onDone(res);
    } catch (err) {
      setError(err.message);
      setStep("ask");
    }
  };
  if (step === "idle") {
    return <div className="restore">
      <button type="button" className="btn btn-s" onClick={() => setStep("ask")}>Убрать в архив</button>
      {error && <p role="alert" className="error">Не удалось убрать: {error}</p>}
    </div>;
  }
  return <form className="restore" onSubmit={submit}>
    <span className="muted">Убрать сделку в архив? Её можно вернуть из «Исключённых».</span>
    <label className="field" htmlFor={ids + "r"}>Причина
      <select id={ids + "r"} value={reason} onChange={(e) => setReason(e.target.value)}>
        {REASONS.map(([k, label]) => <option key={k} value={k}>{label}</option>)}
      </select>
    </label>
    <label className="field" htmlFor={ids + "n"}>Комментарий
      <input id={ids + "n"} type="text" maxLength={500} value={note} placeholder="необязательно" onChange={(e) => setNote(e.target.value)} />
    </label>
    <span className="actions">
      <button type="submit" className="btn btn-s btn-primary" disabled={step === "busy"}>Убрать</button>
      <button type="button" className="btn btn-s" disabled={step === "busy"} onClick={() => { setStep("idle"); setError(null); }}>Отмена</button>
    </span>
    {error && <p role="alert" className="error">Не удалось убрать: {error}</p>}
  </form>;
}

// On the page of an archived deal: «Вернуть в сделки» through the same restore the archive uses.
export function RestoreDeal({ lotId, onDone }) {
  const [busy, setBusy] = React.useState(false);
  const [error, setError] = React.useState(null);
  const restore = async () => {
    setBusy(true);
    setError(null);
    try {
      onDone(await api.restoreLot(lotId));
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };
  return <div className="restore">
    <span className="muted">Сделка в архиве (Исключённые).</span>
    <button type="button" className="btn btn-s" disabled={busy} onClick={restore}>Вернуть в сделки</button>
    {error && <p role="alert" className="error">Не удалось вернуть: {error}</p>}
  </div>;
}
