import { useState, type FormEvent } from "react";
import { invoke } from "@tauri-apps/api/core";

export interface Settings {
  mode: "local" | "external";
  endpoint: string;
  model: string;
  vision: boolean;
  transcription: string;
  embedding: string;
  workspace: string;
  notifications: boolean;
}

export interface Connection extends Settings {
  secret: string;
  reuseSecret: boolean;
}

function empty(mode: Settings["mode"]): Settings {
  return { mode, endpoint: "", model: "", vision: false, transcription: "", embedding: "", workspace: "", notifications: false };
}

export function ConnectionForm({ saved, initial, bound, hasSecret, busy, error, editing, onConnect, onRestore }: {
  saved?: Settings | null;
  initial?: Settings;
  bound: string;
  hasSecret: boolean;
  busy: boolean;
  error: string;
  editing?: boolean;
  onConnect: (connection: Connection) => void;
  onRestore?: () => void;
}) {
  const [fields, setFields] = useState(initial ?? saved ?? empty("local"));
  const [secret, setSecret] = useState("");
  const [replace, setReplace] = useState(false);
  const [pickerError, setPickerError] = useState("");
  const local = fields.mode === "local";
  const matches = hasSecret && fields.mode === saved?.mode && fields.endpoint.trim() === saved.endpoint;
  const reuseSecret = matches && !replace;

  function switchMode(mode: Settings["mode"]) {
    if (fields.mode === mode) return;
    setSecret("");
    setReplace(false);
    setPickerError("");
    setFields(saved?.mode === mode ? saved : empty(mode));
  }

  async function choose() {
    setPickerError("");
    try {
      const workspace = await invoke<string | null>("choose_workspace");
      if (workspace) setFields((current) => ({ ...current, workspace }));
    } catch (reason) { setPickerError(String(reason)); }
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    onConnect({
      ...fields, endpoint: fields.endpoint.trim(), model: fields.model.trim(), transcription: fields.transcription.trim(), embedding: fields.embedding.trim(),
      workspace: local ? bound || fields.workspace : "", secret: reuseSecret ? "" : secret, reuseSecret,
    });
    setSecret("");
  }

  return <form className="connection-form" onSubmit={submit} autoComplete="off">
    <fieldset disabled={busy}>
      <legend className="sr-only">服务位置</legend>
      <div className="connection-switch">
        <button type="button" aria-pressed={local} onClick={() => switchMode("local")}>在本机运行</button>
        <button type="button" aria-pressed={!local} onClick={() => switchMode("external")}>连接已有服务</button>
      </div>
      <p className="connection-hint">{local
        ? "记录保存在此电脑。对话内容会发送到你指定的模型接口。"
        : "会话、任务和文件操作在指定服务上执行。关闭客户端不会停止它。"}</p>
      <label>{local ? "模型接口地址" : "dotClaw 服务地址"}
        <input type="url" required autoCapitalize="none" spellCheck={false} value={fields.endpoint}
          placeholder={local ? "https://api.example.com/v1" : "https://claw.example.com"}
          onChange={(event) => { setSecret(""); setFields({ ...fields, endpoint: event.target.value }); }} />
      </label>
      {local && <label>聊天模型
        <input required maxLength={200} spellCheck={false} value={fields.model} placeholder="填写支持工具调用的模型标识"
          onChange={(event) => setFields({ ...fields, model: event.target.value })} />
      </label>}
      {reuseSecret ? <div className="connection-line"><span>{local ? "模型密钥" : "访问令牌"}已保存</span>
        <button type="button" onClick={() => setReplace(true)}>更换</button></div> :
        <label>{local ? "模型密钥" : "访问令牌"}
          <input type="password" autoComplete="new-password" value={secret} spellCheck={false} placeholder="仅本机回环地址可以留空"
            onChange={(event) => setSecret(event.target.value)} />
        </label>}
      <p className="connection-note">{local ? "兼容 OpenAI Chat Completions。" : "使用服务根地址。外网需 HTTPS 和 Bearer 令牌。"}凭据由 Windows 按用户加密保存。</p>
      {local && <details>
        <summary>工作目录、识图、转写与向量模型</summary>
        <div className="connection-options">
          <div><div className="connection-line"><span>工作目录</span>
            {!bound && <button type="button" onClick={() => void choose()}>选择文件夹</button>}
          </div>
          <p className="connection-note">{bound || fields.workspace || "默认使用独立目录"}</p>
          <p className="connection-note">{bound ? "此目录已与本机工作区绑定。" : "工具将在此目录内工作。首次启用后固定，建议选择专用空目录。"}</p></div>
          <label className="connection-check"><input type="checkbox" checked={fields.vision}
            onChange={(event) => setFields({ ...fields, vision: event.target.checked })} />聊天模型支持识图</label>
          <label>转写模型（可选）
            <input maxLength={200} placeholder="使用同一接口，留空关闭语音转写" value={fields.transcription}
              onChange={(event) => setFields({ ...fields, transcription: event.target.value })} />
          </label>
          <label>向量模型（可选）
            <input maxLength={200} placeholder="使用同一接口，留空关闭向量检索" value={fields.embedding}
              onChange={(event) => setFields({ ...fields, embedding: event.target.value })} />
          </label>
        </div>
      </details>}
      {local && <label className="connection-check"><input type="checkbox" checked={fields.notifications}
        onChange={(event) => setFields({ ...fields, notifications: event.target.checked })} />允许向 Windows 发送本机提醒</label>}
      {editing && <p className="connection-hint">{saved?.mode === "local" ? "重新连接会停止本机工作区。请先处理正在执行的任务。" : "重新连接会关闭当前页面，外部服务继续运行。"}</p>}
      {editing && saved?.mode === "external" && (local || fields.endpoint.trim() !== saved.endpoint || (hasSecret && !reuseSecret) || !!secret) &&
        <p className="connection-hint">切换工作区或更换令牌后，即使再连回原服务，也无法恢复这里的草稿和置顶。请先复制需要保留的内容。</p>}
      {(error || pickerError) && <p role="alert" className="connection-error">{pickerError || error}</p>}
      <div className="connection-actions">
        {onRestore && <button type="button" onClick={onRestore}>重试上次连接</button>}
        <button type="submit" className="connection-submit">{busy ? "正在连接…" : editing ? "应用并重新连接" : local ? "启动本机工作区" : "连接工作区"}</button>
      </div>
    </fieldset>
  </form>;
}
