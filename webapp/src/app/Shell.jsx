import React from "react";
import { NavLink, Outlet, useNavigate } from "react-router";
import { onUnauthorized } from "./api.js";
import { ExportDialog } from "./ExportDialog.jsx";

const NAV = [["/deals", "Сделки"], ["/excluded", "Исключённые"], ["/stats", "Статистика"], ["/platforms", "Площадки"], ["/settings", "Настройки"]];

export function Shell() {
  const navigate = useNavigate();
  const [exporting, setExporting] = React.useState(false);
  React.useEffect(() => onUnauthorized(() => navigate("/login", { replace: true })), [navigate]);
  return <div className="app">
    <header className="topbar">
      <span className="wordmark">Робот маркетплейсов ПО</span>
      <nav className="nav">{NAV.map(([to, label]) => <NavLink key={to} to={to} end={to === "/"}>{label}</NavLink>)}</nav>
      <span style={{ position: "relative" }}>
        <button type="button" className="btn btn-s" onClick={() => setExporting(!exporting)}>Excel</button>
        {exporting && <ExportDialog onClose={() => setExporting(false)} />}
      </span>
    </header>
    <main className="page"><Outlet /></main>
  </div>;
}
