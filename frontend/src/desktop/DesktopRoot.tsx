import { useEffect, useRef, useState, type ReactNode } from "react";
import { invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";
import { createPortal } from "react-dom";
import { DesktopLayout, type LayoutProps } from "./DesktopLayout";
import { App } from "../App";
import { getNotification } from "../api";
import type { NotificationItem } from "../types";
import { ConnectionForm, type Connection, type Settings } from "./ConnectionForm";
import { DesktopOptions } from "./DesktopOptions";
import { bindDesktop, desktopConnected } from "./transport";
import { handleLink } from "./links";
import "./desktop.css";
import "./work-pages.css";

interface Reply {
  state: "setup" | "error" | "ready";
  port: number;
  token: string;
  scope: string;
  settings: Settings | null;
  hasSecret: boolean;
  workspace: string;
  message: string;
}

type Action = { kind: "assistant" | "notifications" | "settings"; item?: NotificationItem; notice?: string };

export interface DesktopControls {
  action?: Action;
  mode: Settings["mode"];
  connection: ReactNode;
  options: ReactNode;
  layout: (props: LayoutProps) => ReactNode;
}

function message(reason: unknown) {
  return reason instanceof Error ? reason.message : String(reason);
}

export function DesktopRoot() {
  const [startupTheme] = useState(() => {
    try { return localStorage.getItem("dotclaw.theme") === "light" ? "light" : "dark"; }
    catch { return "dark"; }
  });
  const [reply, setReply] = useState<Reply | null>(null);
  const [initial, setInitial] = useState<Settings>();
  const [busy, setBusy] = useState(true);
  const [pending, setPending] = useState<Action>();
  const [blocked, setBlocked] = useState<HTMLDialogElement | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [action, setAction] = useState<Action>();
  const launching = useRef(false);
  const ready = !busy && !error && reply?.state === "ready";
  const local = reply?.settings?.mode === "local";

  async function connect(connection: Connection | null) {
    if (launching.current) return;
    launching.current = true;
    setBusy(true);
    setPending(undefined);
    setError("");
    setNotice("");
    if (connection) {
      const { mode, endpoint, model, vision, transcription, embedding, workspace, notifications } = connection;
      setInitial({ mode, endpoint, model, vision, transcription, embedding, workspace, notifications });
    }
    try {
      const result = await invoke<Reply>("connect", { connection });
      if (result.state === "ready") {
        if (desktopConnected()) {
          // 销毁旧文档的请求、订阅、历史定位与存储分区，刷新时宿主复用刚启动的服务。
          window.location.replace("/");
          return;
        }
        bindDesktop(result);
        setInitial(undefined);
        setReply(result);
      } else {
        setReply((previous) => result.settings || !previous ? result : previous);
        setError(result.message);
        await invoke("show_window");
      }
    } catch (reason) {
      setError(message(reason));
      void invoke("show_window").catch((failure) => setError(message(reason) + " " + message(failure)));
    }
    setBusy(false);
    launching.current = false;
  }

  useEffect(() => { document.title = "dotClaw"; void connect(null); }, []);

  // 托盘和通知只提出导航意图。编辑、确认等模态操作让用户自己结束。
  useEffect(() => {
    if (!pending || !ready) { setBlocked(null); return; }
    const dialog = document.querySelector<HTMLDialogElement>("dialog[open]");
    if (!dialog) {
      setNotice(pending.notice || "");
      setAction(pending); setBlocked(null); setPending(undefined);
      return;
    }
    setBlocked(dialog);
    const observer = new MutationObserver(() => {
      if (!dialog.open || !dialog.isConnected) setBlocked(null);
    });
    observer.observe(document.body, { childList: true, subtree: true, attributes: true, attributeFilter: ["open"] });
    return () => observer.disconnect();
  }, [pending, ready, blocked]);

  useEffect(() => {
    if (!ready) return;
    let active = true;
    let lastAction = 0;
    const report = (reason: unknown) => { if (active) setNotice(message(reason)); };
    async function wake() {
      const intent = await invoke<string | null>("take_action");
      if (!intent || !active) return;
      const revision = ++lastAction;
      setNotice("");
      setPending(undefined);
      if (intent === "assistant" || intent === "notifications" || intent === "settings") {
        setPending({ kind: intent });
      } else if (intent.startsWith("notification:")) {
        if (!local) { setNotice("这条提醒来自本机。请先切回本机工作区。"); return; }
        try {
          const item = await getNotification(Number(intent.slice("notification:".length)));
          if (!active || revision !== lastAction) return;
          if (item.superseded_at || (item.kind === "reminder" && !item.members.length) ||
              (item.kind === "background" && !item.background_job_id)) throw new Error("通知已失效，请查看最新记录。");
          setPending({ kind: "notifications", item });
        } catch (reason) {
          if (active && revision === lastAction) {
            setPending({ kind: "notifications", notice: "无法打开原通知。" + message(reason) });
          }
        }
      }
    }
    const unlisten = listen("desktop-wake", () => { void wake().catch(report); });
    void unlisten.then(() => { if (active) return wake(); }).catch(report);
    const click = (event: MouseEvent) => handleLink(event, report);
    document.addEventListener("click", click);
    return () => {
      active = false;
      document.removeEventListener("click", click);
      void unlisten.then((dispose) => dispose()).catch((reason) => console.error("无法释放桌面监听", reason));
    };
  }, [ready, local]);

  useEffect(() => {
    if (!ready) return;
    let active = true;
    let timer = 0;
    async function check() {
      try {
        const alive = await invoke<boolean>("service_alive");
        if (!active || launching.current) return;
        if (alive) { timer = window.setTimeout(check, 5000); return; }
        const key = "dotclaw.last-service-restart";
        if (Date.now() - Number(sessionStorage.getItem(key)) < 60000) {
          setError("服务连续退出，已停止自动恢复。请检查连接后重试，核对之前的任务状态。");
          await invoke("show_window");
          return;
        }
        sessionStorage.setItem(key, String(Date.now()));
        await connect(null);
      } catch (reason) { if (active) setError("无法检查本机服务。" + message(reason)); }
    }
    timer = window.setTimeout(check, 5000);
    return () => { active = false; window.clearTimeout(timer); };
  }, [ready]);

  const form = <ConnectionForm saved={reply?.settings} initial={initial} bound={reply?.workspace || ""}
    hasSecret={reply?.hasSecret ?? false} busy={busy} editing={ready} error={error}
    onConnect={(connection) => void connect(connection)}
    onRestore={error ? () => void connect(null) : undefined} />;

  if (!ready) return <main className="desktop-start" data-theme={startupTheme}>
    <div className="desktop-start-content">
      <header className="desktop-brand"><img src="/desktop-icon.svg" width="38" height="38" alt="" />dotClaw</header>
      {busy ? <div role="status" className="desktop-loading">
        <span aria-hidden="true" />{initial?.mode === "local" ? "正在启动本机工作区…" : "正在连接工作区…"}
      </div> : <>
        <h1>{error ? "检查工作区连接" : "打开工作区"}</h1>
        {form}
      </>}
    </div>
  </main>;

  return <>
    <App desktop={{
      action, mode: local ? "local" : "external", connection: form, options: <DesktopOptions local={local} />,
      layout: (props) => <DesktopLayout {...props} local={local} host={local ? "" : new URL(reply!.settings!.endpoint).host}
        notice={notice} clearNotice={() => setNotice("")} />,
    }} />
    {blocked && pending && createPortal(<div className="desk-deferred" role="status">
      <span>结束当前操作后将打开{pending.kind === "assistant" ? "个人助理" : pending.kind === "settings" ? "设置" : "通知目标"}</span>
      <button type="button" onClick={() => setPending(undefined)}>取消跳转</button>
    </div>, blocked)}
  </>;
}
