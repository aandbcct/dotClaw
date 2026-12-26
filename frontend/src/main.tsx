import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { isTauri } from "@tauri-apps/api/core";

import { App } from "./App";
import "./styles.css";

const root = createRoot(document.getElementById("root")!);
if (isTauri()) {
  void import("./desktop/DesktopRoot").then(({ DesktopRoot }) => root.render(<DesktopRoot />));
} else {
  root.render(<StrictMode><App /></StrictMode>);
}
