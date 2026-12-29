import { useEffect, useState, type FormEvent } from "react";
import { ApiError, requestJson } from "./api";
import { desktopConnected } from "./desktop/transport";
import "./connectors.css";

const endpoint = "/api/v1/connectors";
const states = {
  available: "未安装", connecting: "连接中", connected: "已连接",
  disconnected: "已停止", failed: "连接失败",
};
const kinds = { remote: "远程 MCP", npm: "本地 npm", uv: "本地 uv", native: "内置" };

interface Connector {
  id: string;
  name: string;
  category: string;
  description: string;
  kind: keyof typeof kinds;
  help_url: string;
  state: keyof typeof states;
  detail: string;
  fields: { key: string; label: string; secret: boolean; required: boolean; hint: string }[];
  can_write: boolean;
  can_watch: boolean;
  write_enabled: boolean;
  watch_enabled: boolean;
  page_url?: string;
  page_binding?: string;
  exploration_subject?: string;
  tools: string[];
  disabled_tools?: string[];
  source: { status: string; last_success: string | null; last_error: string | null; interval: number } | null;
}
type Preview = { preview_ref: string; count: number; more: boolean };
type Action = "install" | "disconnect" | "reconnect" | "update" | "uninstall" | "preview" | "watch" | "unwatch" | "explore" | "unexplore";

export function ConnectorsPanel() {
  const [items, setItems] = useState<Connector[]>();
  const [revision, setRevision] = useState(0);
  const [failed, setFailed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [query, setQuery] = useState("");
  const [category, setCategory] = useState("");
  const [open, setOpen] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    const signal = controller.signal;
    requestJson<{ items: Connector[] }>(endpoint, { signal }).then(
      (result) => { if (!signal.aborted) setItems(result.items); },
      () => { if (!signal.aborted) setFailed(true); },
    );
    return () => controller.abort();
  }, [revision]);

  function refresh() {
    setItems(undefined);
    setFailed(false);
    setRevision((value) => value + 1);
  }

  const categories = [...new Set(items?.map((item) => item.category))];
  const search = query.trim().toLocaleLowerCase();
  const filtered = items?.filter((item) => (!category || item.category === category)
    && [item.name, item.description, item.id, item.category, ...item.tools, ...(item.disabled_tools ?? [])]
      .some((text) => text.toLocaleLowerCase().includes(search)));

  return <section className="connectors">
    <div className="settings-section-heading">
      <div className="connector-line">
        <h3>连接器</h3>
        <button type="button" disabled={busy || (!items && !failed)} onClick={refresh}>
          {failed ? "重新读取" : "刷新状态"}
        </button>
      </div>
      <p>{desktopConnected() ? "授权信息由 Windows 按当前用户加密保存。" : "Windows 使用 DPAPI 加密保存授权信息，其他系统仅使用当前用户私有文件保存。"}调用外部服务时会向其发送必要数据，读取结果可能进入模型上下文。</p>
    </div>
    {failed ? <p role="alert" className="settings-error">无法读取连接器，请检查本地服务。</p>
      : !items ? <p role="status" className="settings-loading">正在读取连接器…</p>
      : <>
        <div className="connector-filters">
          <input type="search" aria-label="搜索连接器" placeholder="搜索服务或工具…" disabled={busy}
            value={query} onChange={(event) => setQuery(event.target.value)} />
          <select aria-label="连接器分类" value={category} disabled={busy}
            onChange={(event) => setCategory(event.target.value)}>
            <option value="">全部分类</option>
            {categories.map((name) => <option key={name}>{name}</option>)}
          </select>
        </div>
        {!filtered?.length && <p className="settings-empty">{items.length ? "没有匹配的连接器" : "暂无连接器"}</p>}
        {categories.map((name) => {
          const group = filtered?.filter((item) => item.category === name);
          if (!group?.length) return null;
          return <div key={name}>
            <h4>{name} · {group.length}</h4>
            {group.map((item) => <article className="settings-card" key={item.id} aria-label={item.name}>
              <button type="button" className="connector-summary" disabled={busy} aria-expanded={open === item.id}
                onClick={() => setOpen(open === item.id ? "" : item.id)}>
                <span><strong>{item.name}</strong><small>{item.description}</small></span>
                <span className="connector-state" data-state={item.state}>{states[item.state]}</span>
                {desktopConnected() ? <span className="desk-connector-action">
                  {open === item.id ? "收起" : item.state === "available" ? "配置安装" : "管理"}
                </span> : <span aria-hidden="true">{open === item.id ? "−" : "+"}</span>}
              </button>
              {open === item.id && <ConnectorControls item={item} busy={busy} setBusy={setBusy}
                onChange={(next) => {
                  setItems(items.map((entry) => entry.id === item.id ? next : entry));
                  window.dispatchEvent(new Event("dotclaw:source-change"));
                }} />}
            </article>)}
          </div>;
        })}
      </>}
  </section>;
}

function ConnectorControls({ item, busy, setBusy, onChange }: {
  item: Connector; busy: boolean; setBusy: (busy: boolean) => void; onChange: (next: Connector) => void;
}) {
  const [mode, setMode] = useState<"manage" | "authorize" | "remove">("manage");
  const [preview, setPreview] = useState<Preview>();
  const [error, setError] = useState("");
  const installed = item.state !== "available";
  const connected = item.state === "connected";
  const source = item.source;
  const [subject, setSubject] = useState("");

  async function run(action: Action, body: object = {}) {
    setBusy(true);
    setError("");
    setPreview(undefined);
    try {
      const result = await requestJson<Connector & Partial<Preview>>(
        `${endpoint}/${encodeURIComponent(item.id)}/${action}`,
        { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) },
      );
      // 试读引用只在当前确认步骤保留，切换服务或发起其他操作即失效。
      const { preview_ref, count, more, ...next } = result;
      onChange(next);
      if (action === "preview") {
        if (!preview_ref || count === undefined || more === undefined) {
          setError("试读结果不完整，请重新试读。");
          return;
        }
        setPreview({ preview_ref, count, more });
      }
      setMode("manage");
    } catch (reason) {
      // 仅展示管理接口的脱敏错误，网络异常不回显原文，也不重放写请求。
      setError(reason instanceof ApiError ? reason.message : "无法确认操作结果，请刷新状态后再试。");
    } finally {
      setBusy(false);
    }
  }

  function install(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    const values = Object.fromEntries(item.fields.map(({ key }) => [key, data.get(key)]));
    const write_enabled = item.can_write && data.has("grant-write");
    form.reset();
    void run("install", { values, write_enabled });
  }

  return <div className="connector-body">
    <div className="connector-line">
      <span>{kinds[item.kind]}{installed && (item.write_enabled ? " · 已授权写入，仍需审批" : " · 只读")}</span>
      {item.help_url && <a href={item.help_url} target="_blank" rel="noreferrer">接入说明 ↗</a>}
    </div>
    {item.kind === "npm" && <p>安装和运行前，请确保本机已安装 Node.js 和 npm，可从命令行调用。</p>}
    {item.kind === "uv" && <p>安装和更新前，请确保本机已安装 uv，可从命令行调用。</p>}
    {item.detail && <p className={item.state === "failed" ? "settings-error" : ""}>{item.detail}</p>}
    {!!item.tools.length && <details>
      <summary>已注册工具 · {item.tools.length}</summary>
      <div className="tag-row">{item.tools.map((tool) => <span key={tool}>{tool}</span>)}</div>
    </details>}
    {!!item.disabled_tools?.length && <div>
      <p>以下工具已禁用。重新授权后，需重新选择权限。</p>
      <div className="tag-row">{item.disabled_tools.map((tool) => <span key={tool}>{tool}</span>)}</div>
    </div>}
    <fieldset disabled={busy}>
      {!installed || mode === "authorize" ? <form autoComplete="off" onSubmit={install}>
        {installed && <p>重新授权会替换原配置并停止持续读取。请重新填写必要信息并重新选择权限。</p>}
        {item.fields.map((field) => <label className="connector-field" key={field.key}>
          <span>{field.label}{!field.required && "（可选）"}</span>
          <input name={field.key} required={field.required} type={field.secret ? "password" : "text"}
            autoComplete={field.secret ? "new-password" : "off"} spellCheck={false} />
          {field.hint && <small>{field.hint}</small>}
        </label>)}
        {item.can_write && <label className="connector-write">
          <input type="checkbox" name="grant-write" />允许写入，执行时仍需审批
        </label>}
        <div className="connector-actions">
          <button className="primary-button" type="submit">{installed ? "确认重新授权" : "安装并授权"}</button>
          {installed && <button type="button" onClick={() => setMode("manage")}>取消</button>}
        </div>
      </form> : mode === "remove" ? <>
        <p>卸载将停止采集并删除本地授权，保留已有历史和外部内容。请到服务方单独撤销账号授权。</p>
        <div className="connector-actions">
          <button type="button" className="danger-button" onClick={() => run("uninstall")}>确认卸载</button>
          <button type="button" onClick={() => setMode("manage")}>取消</button>
        </div>
      </> : <>
        <div className="connector-actions">
          {(connected || item.state === "connecting" || item.state === "failed") &&
            <button type="button" onClick={() => run("disconnect")}>停止连接</button>}
          {!connected && item.state !== "connecting" &&
            <button type="button" className="primary-button" onClick={() => run("reconnect")}>重新连接</button>}
          {(item.kind === "npm" || item.kind === "uv") &&
            <button type="button" onClick={() => run("update")}>更新</button>}
          <button type="button" onClick={() => { setPreview(undefined); setMode("authorize"); }}>重新授权</button>
          <button type="button" className="settings-error" onClick={() => { setPreview(undefined); setMode("remove"); }}>卸载</button>
        </div>
        <p>停止连接会保留本地配置，暂停工具访问和采集。</p>
        {item.page_binding && <div className="connector-watch">
          <strong>允许助理主动查一次 · {item.exploration_subject ? "已开启" : "未开启"}</strong>
          <p>只查这个固定公开页面。每个明确意向七天内至多一次，关闭后停止使用相关材料。不会开启持续读取。</p>
          <p>{item.page_url ?? "请使用不带查询参数的公开页面"}</p>
          {item.exploration_subject ? <>
            <p>页面主题 · {item.exploration_subject}</p>
            <button type="button" onClick={() => run("unexplore", { page_binding: item.page_binding })}>关闭主动查询</button>
          </> : <>
            <label>页面主题（本机匹配）<input value={subject} maxLength={40} placeholder="例如 看海、故宫、Python"
              onChange={event => setSubject(event.target.value)} /></label>
            <button type="button" disabled={!connected || !item.page_url || subject.trim().length < 2}
              onClick={() => run("explore", { page_binding: item.page_binding, subject })}>允许助理主动查一次</button>
          </>}
        </div>}
        {(item.can_watch || item.watch_enabled) && <div className="connector-watch">
          <strong>持续读取 · {item.watch_enabled ? "已开启" : "未开启"}</strong>
          {source && <>
            <p>{source.status} · 间隔 {source.interval} 秒 · 最近成功 {source.last_success ? new Date(source.last_success).toLocaleString() : "暂无"}</p>
            {source.last_error && <p className="settings-error">{source.last_error}</p>}
          </>}
          {item.watch_enabled ? <>
            <p>停止持续读取将结束此来源的采集，保留连接和已有记录。</p>
            <button type="button" className="secondary-button" onClick={() => run("unwatch")}>停止持续读取</button>
          </> : !connected ? <p>请先连接服务，再试读。</p> : <>
            <p>按当前配置定期读取并记录变化，用于主动提醒。首次完整采集建立基线，间隔内消失的变化可能遗漏。</p>
            {preview ? <>
              <p role="status">试读成功，{preview.more ? "至少 " : ""}{preview.count} 条。尚未开启持续读取。</p>
              <div className="connector-actions">
                <button type="button" className="primary-button" onClick={() => run("watch", { preview_ref: preview.preview_ref })}>确认持续读取</button>
                <button type="button" onClick={() => setPreview(undefined)}>取消</button>
              </div>
            </> : <button type="button" className="secondary-button" onClick={() => run("preview")}>试读</button>}
          </>}
        </div>}
      </>}
    </fieldset>
    {busy && <p role="status">正在处理…</p>}
    {error && <p role="alert" className="settings-error">{error}</p>}
  </div>;
}
