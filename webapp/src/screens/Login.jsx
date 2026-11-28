import React from "react";
import { useLocation, useNavigate } from "react-router";
import { api, ApiError } from "../app/api.js";
import { afterLogin } from "../app/RequireLogin.jsx";

export function Login() {
  const navigate = useNavigate();
  const location = useLocation();
  const [login, setLogin] = React.useState("");
  const [password, setPassword] = React.useState("");
  const [err, setErr] = React.useState(null);
  const [busy, setBusy] = React.useState(false);
  async function submit(e) {
    e.preventDefault();
    setBusy(true); setErr(null);
    try { await api.login(login, password); navigate(afterLogin(location.state), { replace: true }); }
    catch (x) { setErr(x instanceof ApiError && (x.status === 401 || x.status === 403) ? "Неверный логин или пароль" : "Не удалось войти. Попробуйте ещё раз"); }
    finally { setBusy(false); }
  }
  return <main className="login">
    <form className="card login-card" onSubmit={submit}>
      <div className="wordmark">Робот маркетплейсов ПО</div>
      <h1>Вход</h1>
      <label className="field">Логин<input value={login} onChange={(e) => setLogin(e.target.value)} autoComplete="username" required /></label>
      <label className="field">Пароль<input type="password" value={password} onChange={(e) => setPassword(e.target.value)} autoComplete="current-password" required /></label>
      {err && <div role="alert" className="error">{err}</div>}
      <button className="btn btn-primary" type="submit" disabled={busy}>Войти</button>
    </form>
  </main>;
}
