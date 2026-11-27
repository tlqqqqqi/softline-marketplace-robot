import React from "react";
import { NavLink, Outlet, useNavigate } from "react-router";
import { EXPORT_URL, onUnauthorized } from "./api.js";

const NAV = [["/deals", "Сделки"], ["/excluded", "Исключённые"], ["/stats", "Статистика"], ["/platforms", "Площадки"], ["/settings", "Настройки"]];

export function Shell() {
  const navigate = useNavigate();
  React.useEffect(() => onUnauthorized(() => navigate("/login", { replace: true })), [navigate]);
  return <div className="app">
    <header className="topbar">
      <span className="wordmark">Робот маркетплейсов ПО</span>
      <nav className="nav">{NAV.map(([to, label]) => <NavLink key={to} to={to} end={to === "/"}>{label}</NavLink>)}</nav>
      <a className="btn btn-s" href={EXPORT_URL}>Excel</a>
    </header>
    <main className="page"><Outlet /></main>
  </div>;
}
