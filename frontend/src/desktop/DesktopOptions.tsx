import { invoke } from "@tauri-apps/api/core";
import { useEffect, useState } from "react";

export function DesktopOptions({ local }: { local: boolean }) {
  const [autoStart, setAutoStart] = useState<boolean | null>(null);
  const [shortcut, setShortcut] = useState<boolean | null>(null);
  const [updates, setUpdates] = useState<boolean | null>(null);
  const [pending, setPending] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  useEffect(() => {
    const fail = (reason: unknown) => setError(String(reason));
    void invoke<boolean>("login_start", { enabled: null }).then(setAutoStart, fail);
    void invoke<boolean>("shortcut_available").then(setShortcut, fail);
    void invoke<boolean>("updates_enabled").then(setUpdates, fail);
  }, []);

  async function apply(enabled?: boolean) {
    setPending(true);
    setError("");
    setNotice("");
    try {
      if (enabled === undefined) setNotice(await invoke<string>("check_update"));
      else setAutoStart(await invoke<boolean>("login_start", { enabled }));
    } catch (reason) { setError(String(reason)); }
    finally { setPending(false); }
  }

  return <section className="desktop-options" aria-label="桌面行为">
    <h3>桌面行为</h3>
    <label className="connection-check"><input type="checkbox" checked={autoStart === true} disabled={autoStart === null || pending}
      onChange={(event) => void apply(event.target.checked)} />登录 Windows 后在托盘启动</label>
    <p className="connection-note">关闭窗口后可从系统托盘重新打开。{local ? "本机工作区继续运行。" : "退出客户端也不会停止外部服务。"}</p>
    {shortcut !== null && <div className="connection-line"><span>唤起个人助理</span>
      {shortcut ? <kbd>Ctrl + Alt + Space</kbd> : <span>快捷键不可用，请使用托盘菜单</span>}</div>}
    <div className="connection-line"><span>搜索与跳转</span><kbd>Ctrl + K</kbd></div>
    <div className="connection-line"><span>新对话</span><kbd>Ctrl + N</kbd></div>
    <div className="connection-line"><span>切换已打开的页面</span><kbd>Ctrl + Tab</kbd></div>
    <div className="connection-line"><span>折叠或展开侧栏</span><kbd>Ctrl + B</kbd></div>
    <div className="connection-line"><span>关闭当前页，保留工作</span><kbd>Ctrl + W</kbd></div>
    <div className="connection-line"><span>打开设置</span><kbd>Ctrl + ,</kbd></div>
    {updates !== null && <div className="connection-line"><span>客户端更新</span>{updates ?
      <button type="button" disabled={pending} onClick={() => void apply()}>检查更新</button> : <span>此版本未配置更新渠道</span>}</div>}
    <div className="connection-line desktop-exit"><span>{local ? "同时停止本机托管服务" : "外部服务继续运行"}</span><button type="button" onClick={() => void invoke("quit").catch((reason) => setError(String(reason)))}>退出 dotClaw</button></div>
    {notice && <p role="status">{notice}</p>}
    {error && <p className="connection-error" role="alert">{error}</p>}
  </section>;
}
