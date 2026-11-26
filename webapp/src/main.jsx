import React from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router";
import "./app/tokens.css";
import "./app/app.css";
import { App } from "./app/App.jsx";

createRoot(document.getElementById("root")).render(<React.StrictMode><BrowserRouter><App /></BrowserRouter></React.StrictMode>);
