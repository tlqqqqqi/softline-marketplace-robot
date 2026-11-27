import React from "react";
import { Navigate, Route, Routes } from "react-router";
import { Shell } from "./Shell.jsx";
import { Deals } from "../screens/Deals.jsx";
import { Deal } from "../screens/Deal.jsx";
import { Excluded } from "../screens/Excluded.jsx";
import { Stats } from "../screens/Stats.jsx";
import { Platforms } from "../screens/Platforms.jsx";
import { Settings } from "../screens/Settings.jsx";
import { Login } from "../screens/Login.jsx";
import { Start } from "../screens/Start.jsx";
import { PublicShell, ShowcaseDeal, ShowcaseList } from "../screens/Showcase.jsx";

// Public: the start page and the showcase «Идеальные заявки» (/ideal). Private: everything under the Shell.
export function App() {
  return <Routes>
    <Route index element={<Start />} />
    <Route path="/login" element={<Login />} />
    <Route path="/ideal" element={<PublicShell />}>
      <Route index element={<ShowcaseList />} />
      <Route path=":id" element={<ShowcaseDeal />} />
    </Route>
    <Route element={<Shell />}>
      <Route path="deals" element={<Deals />} />
      <Route path="deals/:id" element={<Deal />} />
      <Route path="excluded" element={<Excluded />} />
      <Route path="stats" element={<Stats />} />
      <Route path="platforms" element={<Platforms />} />
      <Route path="settings/:section?" element={<Settings />} />
      <Route path="*" element={<Navigate to="/deals" replace />} />
    </Route>
  </Routes>;
}
