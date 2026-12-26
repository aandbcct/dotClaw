import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Paperclip } from "lucide-react";
import { ApiError, askMedia, deleteMedia, downloadMedia, listMedia, mediaOptions, type MediaItem, type MediaOptions, type MediaQuestion } from "./api";
import { Dialog } from "./Dialog";
import { desktopConnected, displayModel, saveDesktopFile } from "./desktop/transport";
import { ReadAloud } from "./VoiceControls";
import "./media.css";

export type CreateMediaSession = (model: string, signal: AbortSignal, onCreated: (id: string) => void) => Promise<string>;

interface Props {
  owner: string; model?: string; initialFiles: File[];
  createSession?: CreateMediaSession; onCreated: (id: string) => void;
  onClose: () => void; onQuote: (answer: string) => void;
}

function fileError(files: File[]) {
  if (files.length > 1) return "一次只能选择一份材料。";
  if (files[0]?.size === 0) return "请选择非空文件。";
  if (files[0]?.size > 5 * 1024 * 1024) return "文件不能超过 5 MiB。";
  return "";
}

// 只检查编码头，尺寸通过前不把原件交给浏览器图像解码器。
function previewError(name: string, encoded: string) {
  const bytes = atob(encoded);
  const uint16 = (offset: number) => bytes.charCodeAt(offset) * 256 + bytes.charCodeAt(offset + 1);
  const mismatch = "文件头与图片类型不符，请重新选择。";
  const missing = "无法读取图片尺寸，请重新选择。";
  let width = 0, height = 0;
  if (/\.png$/i.test(name)) {
    if (!bytes.startsWith("\x89PNG\r\n\x1a\n")) return mismatch;
    if (bytes.length < 33 || !bytes.startsWith("\x00\x00\x00\x0dIHDR", 8)) return missing;
    width = uint16(16) * 65536 + uint16(18);
    height = uint16(20) * 65536 + uint16(22);
  } else {
    if (!bytes.startsWith("\xff\xd8\xff")) return mismatch;
    // 按段长度跳过元数据，避免误读内嵌缩略图或压缩数据中的标记。
    let offset = 2;
    while (offset < bytes.length) {
      if (bytes.charCodeAt(offset) !== 0xff) return missing;
      while (bytes.charCodeAt(offset) === 0xff) offset++;
      const marker = bytes.charCodeAt(offset++);
      // 帧头之前不应遇到独立标记、扫描起点或图像结束，不能把后续字节当作段长。
      if (marker < 0xc0 || (marker >= 0xd0 && marker <= 0xda) || offset + 2 > bytes.length) return missing;
      const length = uint16(offset);
      if (length < 2 || offset + length > bytes.length) return missing;
      if (marker >= 0xc0 && marker <= 0xcf && ![0xc4, 0xc8, 0xcc].includes(marker)) {
        if (length < 11 || length !== 8 + 3 * bytes.charCodeAt(offset + 7)) return missing;
        height = uint16(offset + 3);
        width = uint16(offset + 5);
        break;
      }
      offset += length;
    }
  }
  if (!width || !height) return missing;
  if (width > 16384 || height > 16384 || width * height > 12_000_000) {
    return "图片不能超过 1200 万像素，单边不能超过 16384 像素。";
  }
  return "";
}

export function MediaDialog({ owner, model, initialFiles, createSession, onCreated, onClose, onQuote }: Props) {
  const [initialOwner] = useState(owner);
  const [initialModel] = useState(model);
  const [options, setOptions] = useState<MediaOptions>();
  const [items, setItems] = useState<MediaItem[]>([]);
  const [item, setItem] = useState<MediaItem | null>(null);
  const [file, setFile] = useState<File | null>(() => fileError(initialFiles) ? null : initialFiles[0] || null);
  const [data, setData] = useState("");
  const [error, setError] = useState(() => fileError(initialFiles));
  const [temporary, setTemporary] = useState(false);
  const [question, setQuestion] = useState("");
  const [page, setPage] = useState("");
  const [reread, setReread] = useState(false);
  const [busy, setBusy] = useState(false);
  const [deleting, setDeleting] = useState<{ id: string; fileOnly: boolean } | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const request = useRef<AbortController | null>(null);
  const lastTurn = useRef<HTMLElement>(null);
  const expected = initialModel || options?.model || "";
  const name = item?.name || file?.name || "";
  const image = /\.(png|jpe?g)$/i.test(name);
  const pdf = /\.pdf$/i.test(name);
  const needsVision = image && (!item || reread);
  const noVision = needsVision && !options?.vision_models.includes(expected);

  useLayoutEffect(() => {
    const controller = new AbortController();
    request.current = controller;
    const { signal } = controller;
    // 首问创建会话后沿用用户已看过的模型，不重新加载覆盖刚返回的问答。
    void Promise.allSettled([mediaOptions(initialOwner, signal), initialOwner === "new" ? { items: [] } : listMedia(initialOwner, signal)])
      .then(([value, history]) => {
        if (signal.aborted) return;
        if (value.status === "fulfilled") setOptions(value.value);
        if (history.status === "fulfilled") setItems(history.value.items);
        if (value.status === "rejected" || history.status === "rejected") {
          const reason = value.status === "rejected" ? value.reason : history.status === "rejected" && history.reason;
          setLoadError(reason instanceof ApiError ? reason.message : "读取附件信息失败，请关闭后重试。");
        }
        setLoading(false);
      });
    return () => controller.abort();
  }, [initialOwner]);

  useLayoutEffect(() => {
    if (!file || !options) return;
    // 粘贴和拖入也要在读取文件、创建会话前使用同一份格式清单。
    const filename = file.name.toLowerCase();
    if (!options.file_extensions.some((extension) => filename.endsWith(extension))) {
      setError("不支持这种附件格式，请重新选择。");
      setFile(null);
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      const encoded = (reader.result as string).split(",")[1];
      const problem = /\.(png|jpe?g)$/i.test(file.name) && previewError(file.name, encoded);
      if (problem) { setError(problem); setFile(null); return; }
      setData(encoded);
    };
    reader.onerror = () => setError("文件读取失败，请重新选择。");
    reader.readAsDataURL(file);
    return () => reader.abort();
  }, [file, options]);
  useEffect(() => { lastTurn.current?.scrollIntoView({ block: "nearest" }); }, [item]);

  function select(next: MediaItem | null, upload: File | null = null) {
    setItem(next); setQuestion(""); setPage(""); setReread(false); setError("");
    if (!upload) setTemporary(false);
    if (upload !== file) { setData(""); setFile(upload); }
  }
  function choose(files: File[]) {
    if (!files.length || busy) return;
    const problem = fileError(files);
    if (problem) {
      if (!item) { setFile(null); setData(""); }
      setError(problem);
      return;
    }
    select(null, files[0]);
  }

  async function send() {
    const signal = request.current!.signal;
    const body: MediaQuestion = { expected_model: expected, question: question.trim(), temporary };
    if (item?.id) {
      body.id = item.id; body.revision = item.revision;
    } else {
      body.file = { name, data };
      if (item) {
        // 超出模型参考范围的问答仅留在窗口，始终回传完整轮次。
        let start = item.turns.length;
        let budget = 16000;
        while (start > 0 && item.turns.length - start < 100) {
          const turn = item.turns[start - 1];
          budget -= [...turn.question].length + [...turn.answer].length;
          if (budget < 0) break;
          start--;
        }
        body.history = item.turns.slice(start);
        // 没有历史时服务端按首问处理，不能因此擅自重发图片或扩大 PDF 读取范围。
        if (!body.history.length && ((image && !reread) || (pdf && !page))) {
          setError(image ? "最近一轮问答过长，请勾选「重新读图」后重试。" : "最近一轮问答过长，请指定 PDF 页码后重试。");
          return;
        }
      }
    }
    if (page) body.page = Number(page);
    if (reread || (page && item)) body.reread = true;
    setBusy(true); setError("");
    try {
      const target = owner === "new" && !temporary ? await createSession!(expected, signal, onCreated) : owner;
      signal.throwIfAborted();
      const result = await askMedia(target, body, signal);
      if (signal.aborted) return;
      if (result.id) {
        setItems((current) => [result, ...current.filter((entry) => entry.id !== result.id)]);
        setFile(null); setData("");
      } else if (item && body.history && body.history.length < item.turns.length) {
        const kept = body.history.length;
        result.turns = [...item.turns.slice(0, item.turns.length - kept), ...result.turns];
        result.notice += kept ? `\n本次仅回传最近 ${kept} 轮问答，更早内容仍可在本窗口查看。`
          : "\n最近一轮问答过长，本次仅依据重新读取的材料。";
      }
      setItem(result); setQuestion(""); setReread(false); setPage("");
    } catch (reason) {
      if (!signal.aborted) setError(reason instanceof ApiError ? reason.message : "发送失败，请检查连接和附件历史。");
    } finally { if (!signal.aborted) setBusy(false); }
  }

  async function download(id: string) {
    const signal = request.current!.signal;
    setBusy(true); setError("");
    try {
      const blob = await downloadMedia(owner, id, signal);
      if (signal.aborted) return;
      if (desktopConnected()) {
        const bytes = new Uint8Array(await blob.arrayBuffer());
        if (!signal.aborted) await saveDesktopFile(name, bytes);
        return;
      }
      const link = document.createElement("a");
      link.href = URL.createObjectURL(blob);
      link.download = name;
      link.click();
      window.setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    } catch (reason) {
        if (!signal.aborted) setError(reason instanceof ApiError ? reason.message : desktopConnected() ? "下载或保存原件失败，请检查连接和保存位置。" : "下载原件失败，请检查连接。");
    } finally { if (!signal.aborted) setBusy(false); }
  }

  function requestRemoval(id: string, fileOnly: boolean) {
    // 桌面插件会把 window.confirm 换成异步调用，必须等用户明确确认再提交。
    if (desktopConnected()) setDeleting({ id, fileOnly });
    else if (window.confirm(fileOnly ? "删除原件和解析内容？历史问答会保留。" : "永久删除这份材料和全部问答？")) void remove(id, fileOnly);
  }

  async function remove(id: string, fileOnly: boolean) {
    setDeleting(null);
    const signal = request.current!.signal;
    setBusy(true); setError("");
    try {
      await deleteMedia(owner, id, fileOnly, signal);
      if (signal.aborted) return;
      select(null);
      setItems((current) => current.filter((entry) => entry.id !== id));
      const history = await listMedia(owner, signal);
      if (signal.aborted) return;
      setItems(history.items);
      if (fileOnly) select(history.items.find((entry) => entry.id === id) || null);
    } catch (reason) {
      if (!signal.aborted) setError(reason instanceof ApiError ? reason.message : "无法确认删除结果，请重新打开附件历史。");
    } finally { if (!signal.aborted) setBusy(false); }
  }

  const desktop = desktopConnected();
  const removalActions = item?.id && <>
    {!item.deleted && <button type="button" disabled={busy} onClick={() => requestRemoval(item.id!, true)}>删除原件</button>}
    <button type="button" disabled={busy} onClick={() => requestRemoval(item.id!, false)}>删除整组</button>
  </>;
  return <><Dialog className="media-dialog" title="附件问答" onClose={onClose}>
    <div className="media-body"
      onDragOver={(event) => event.preventDefault()}
      onDrop={(event) => { event.preventDefault(); choose(Array.from(event.dataTransfer.files)); }}
      onPaste={(event) => {
        if (event.clipboardData.files.length) { event.preventDefault(); choose(Array.from(event.clipboardData.files)); }
      }}>
      <div className="media-main">
        <p className="muted">{desktop ? "只读问答，材料与问题发送给 " : "只读核对，不执行操作。材料和问题将发送给模型 "}<strong>{(expected && displayModel(expected)) || (loading ? "读取中…" : "不可用")}</strong>。</p>
        {loadError && <p role="alert">{loadError}</p>}
        <div className={desktop && name ? "desk-materials" : "media-source"}>
          <label className="media-upload" title={desktop && name ? "更换材料，也可以粘贴或拖入，最多 5 MiB" : undefined}>
            {desktop ? <span><Paperclip aria-hidden="true" />{name ? "更换材料" : "选择材料"}<small>也可以粘贴或拖入 · 最多 5 MiB</small></span>
              : "选择、粘贴或拖入一份材料 · 最多 5 MiB"}
            <input type="file" aria-label="选择附件" accept={options?.file_extensions.join(",")} disabled={busy} onChange={(event) => {
              choose(Array.from(event.currentTarget.files || [])); event.currentTarget.value = "";
            }} />
            <small>PNG、JPEG、文本、代码、Markdown、CSV、PDF、DOCX、XLSX</small>
          </label>
          {items.length > 0 && <label><span className={desktop && name ? "sr-only" : undefined}>附件历史</span>
            <select disabled={busy} value={item?.id || ""} onChange={(event) => select(items.find((entry) => entry.id === event.target.value) || null)}>
              <option value="">新材料</option>
              {items.map((entry) => <option key={entry.id} value={entry.id!}>{entry.name} · {entry.turns[0]?.question.slice(0, 28)}{entry.deleted && " · 原件已删除"}</option>)}
            </select>
          </label>}
        </div>
        {name && <>
          <div className="media-actions"><strong title={name}>{name}</strong>
            {file && <span>{file.size.toLocaleString()} 字节</span>}
            {item?.deleted && <span>原件已删除</span>}
            {item?.id ? <>
              {!item.deleted && <button type="button" disabled={busy} onClick={() => void download(item.id!)}>下载原件</button>}
              {desktop ? <details className="desk-manage-file" key={item.id}>
                <summary>管理材料</summary>{removalActions}
              </details> : removalActions}
            </> : <button type="button" disabled={busy} onClick={() => item ? onClose() : select(null)}>{item ? "结束临时问答" : "移除附件"}</button>}
          </div>
          {image && data && <img alt="附件预览" src={`data:image/${/\.png$/i.test(name) ? "png" : "jpeg"};base64,${data}`} />}
          {item?.notice && <p role="note">{item.notice}</p>}
          {item?.turns.map((turn, index) => <article key={index} ref={index === item.turns.length - 1 ? lastTurn : null}>
            <strong>{turn.question}</strong><p>{turn.answer}</p>
            <div className="media-actions">
              <ReadAloud active text={turn.answer} key={item.id || "temporary"} />
              <button type="button" disabled={busy} onClick={() => onQuote(turn.answer)}>引用回答到普通草稿</button>
            </div>
          </article>)}
          {!item?.deleted && <>
            {!item && <label><input type="checkbox" checked={temporary} disabled={busy} onChange={(event) => setTemporary(event.target.checked)} /> 临时问答</label>}
            <small>{temporary ? "关闭或更换材料即清除，追问会再次发送原件和本次问答。引用的回答将保存到普通草稿。" : "原件与问答随对话保留，可单独删除原件。"}</small>
            {item && image && <label><input type="checkbox" checked={reread} disabled={busy} onChange={(event) => setReread(event.target.checked)} /> 重新读图</label>}
            {pdf && <label>指定 PDF 页码（可选，扫描页需要视觉模型）
              <input type="number" min="1" step="1" value={page} disabled={busy} onChange={(event) => setPage(event.target.value)} />
            </label>}
            {noVision && options && <p role="alert">当前模型不支持读图。{options.vision_models.length ? "请切换至 " + options.vision_models.map(displayModel).join("、") : "未配置视觉模型。"}</p>}
          </>}
        </>}
      </div>
      {name && !item?.deleted && <div className="media-compose">
        <textarea aria-label="附件问题" autoComplete="off" rows={desktop ? 2 : 3} value={question} disabled={busy}
          placeholder={item ? "继续追问…" : "想核对什么？留空则概述内容并核对时间与事项。"}
          onChange={(event) => setQuestion(event.target.value)} />
        <button type="button" className="media-send" onClick={() => void send()}
          disabled={busy || loading || !options || !expected || noVision || (!!file && !data) || (!!item && !question.trim()) || (!!page && !/^[1-9]\d*$/.test(page))}>
          {busy ? "处理中…" : item ? "发送追问" : "发送附件问题"}
        </button>
      </div>}
      {error && <p role="alert">{error}</p>}
    </div>
  </Dialog>
  {deleting && <Dialog title={deleting.fileOnly ? "删除原件" : "删除整组"} onClose={() => setDeleting(null)}>
    <p>{deleting.fileOnly
      ? `删除“${name}”的原件和解析内容？已保存的问答会保留。`
      : `永久删除“${name}”和这组问答？此操作无法撤销。`}</p>
    <footer className="dialog-actions">
      <button type="button" className="secondary-button" data-initial-focus onClick={() => setDeleting(null)}>取消</button>
      <button type="button" className="danger-button" onClick={() => void remove(deleting.id, deleting.fileOnly)}>确认删除</button>
    </footer>
  </Dialog>}</>;
}
