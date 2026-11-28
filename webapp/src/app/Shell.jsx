import React from "react";
import { NavLink, Outlet, useNavigate } from "react-router";
import { onUnauthorized } from "./api.js";
import { ExportDialog } from "./ExportDialog.jsx";

const NAV = [["/deals", "Сделки"], ["/excluded", "Исключённые"], ["/stats", "Статистика"], ["/platforms", "Площадки"], ["/settings", "Настройки"]];

export function Shell() {
  const navigate = useNavigate();
  const [exporting, setExporting] = React.useState(false);
  const closeExport = React.useCallback(() => setExporting(false), []);
  React.useEffect(() => onUnauthorized(() => navigate("/login", { replace: true })), [navigate]);
  return <div className="app">
    <header className="topbar">
      <span className="wordmark">Робот маркетплейсов ПО</span>
      <nav className="nav" aria-label="Разделы">{NAV.map(([to, label]) => <NavLink key={to} to={to} end={to === "/"}>{label}</NavLink>)}</nav>
      <span className="export-anchor">
        <button type="button" className="btn btn-s" aria-expanded={exporting} aria-haspopup="dialog" onClick={() => setExporting(!exporting)}>Excel</button>
        {exporting && <ExportDialog onClose={closeExport} />}
      </span>
    </header>
    <main className="page"><Outlet /></main>
  </div>;
}
