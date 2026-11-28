import React from "react";
import { Navigate, Outlet, useLocation } from "react-router";
import { request } from "./api.js";

// There is no anonymous access: the start page and the showcase ask GET /api/me first. Without a session (a 401) the
// visitor goes to /login, which brings them back here (state.from) after the login. A network error or a 5xx is not
// «signed out»: it shows a retry.
export function RequireLogin({ children }) {
  const location = useLocation();
  const [state, setState] = React.useState("checking");
  const [attempt, setAttempt] = React.useState(0);
  React.useEffect(() => {
    let live = true;
    request("GET", "/api/me").then(
      () => live && setState("in"),
      (err) => live && setState(err && err.status === 401 ? "out" : "down"),
    );
    return () => { live = false; };
  }, [attempt]);
  if (state === "checking") return <div className="state" role="status">Проверяем вход…</div>;
  if (state === "out") return <Navigate to="/login" replace state={{ from: location.pathname + location.search }} />;
  if (state === "down") {
    const retry = () => { setState("checking"); setAttempt((n) => n + 1); };
    return (
      <div className="state" role="alert">
        <p>Не удалось связаться с сервером</p>
        <button className="btn" onClick={retry}>Повторить</button>
      </div>
    );
  }
  return children ?? <Outlet />;
}

// Where the login should land: the page the visitor wanted (only an in-app path), else the deal list.
export function afterLogin(state) {
  const from = state && typeof state.from === "string" ? state.from : "";
  return from.startsWith("/") && !from.startsWith("//") && !from.startsWith("/login") ? from : "/deals";
}
