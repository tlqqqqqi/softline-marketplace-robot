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

export function App() {
  return <Routes>
    <Route path="/login" element={<Login />} />
    <Route element={<Shell />}>
      <Route index element={<Deals />} />
      <Route path="deals/:id" element={<Deal />} />
      <Route path="excluded" element={<Excluded />} />
      <Route path="stats" element={<Stats />} />
      <Route path="platforms" element={<Platforms />} />
      <Route path="settings" element={<Settings />} />
      <Route path="*" element={<Navigate to="/" replace />} />
    </Route>
  </Routes>;
}
