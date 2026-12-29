import { useLayoutEffect, useRef, useState } from "react";
import { controlWork, getWork } from "./api";
import type { WorkDetail, WorkKey } from "./types";
import "./work-progress.css";

const owners = { assistant: "助理处理", pausing: "正在暂停", verify: "待核实", user: "由你处理", completed: "已结束" };
const outcomes: Record<string, string> = { queued: "排队中", preparing: "准备中", dispatched: "执行中", completed: "已完成", cancelled: "已取消", partial: "部分完成", failed: "失败", interrupted: "已中断", expired: "已过期", needs_attention: "待核实" };

export function WorkProgress({ item, onDetail, onChange }: {
  item: WorkKey; onDetail?: () => void; onChange?: () => void;
}) {
  const [work, setWork] = useState<WorkDetail>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState("");
  const [choices, setChoices] = useState<Record<string, string>>({});
  const [revision, setRevision] = useState(0);
  const seq = useRef(0);
  const editing = useRef("");
  const submitting = useRef(false);

  useLayoutEffect(() => {
    const controller = new AbortController();
    const refresh = async (hide = false) => {
      if (submitting.current) return;
      const n = ++seq.current;
      if (hide) setWork(undefined);
      if (document.hidden) return;
      try {
        const value = await getWork(item, controller.signal);
        if (n !== seq.current || controller.signal.aborted) return;
        if (editing.current && editing.current !== [item.target, value.version, value.progress_version].join("/")) {
          editing.current = "";
          setChoices({});
          setError("进度已被更新，请重新核对并选择步骤");
        }
        setWork(value);
      } catch (e) {
        if (n !== seq.current || controller.signal.aborted) return;
        setWork(undefined);
        setError(e instanceof Error ? e.message : "进度读取失败，请刷新");
      }
    };
    const reset = () => void refresh(true);
    reset();
    const timer = window.setInterval(() => void refresh(), 4000);
    window.addEventListener("focus", reset);
    document.addEventListener("visibilitychange", reset);
    window.addEventListener("dotclaw:source-change", reset);
    return () => {
      seq.current++;
      controller.abort();
      window.clearInterval(timer);
      window.removeEventListener("focus", reset);
      document.removeEventListener("visibilitychange", reset);
      window.removeEventListener("dotclaw:source-change", reset);
    };
  }, [item.target, item.kind, revision]);
  async function submit(action: "take" | "progress" | "return" | "verify") {
    if (!work || busy) return;
    const n = ++seq.current;
    submitting.current = true;
    setBusy(true); setError("");
    const selected = (key: string) => work.steps.filter((step) => choices[step] === key);
    try {
      const value = await controlWork({ kind: work.kind, target: work.target, action,
        request_id: crypto.randomUUID(), version: work.version, progress_version: work.progress_version,
        done: selected("done"), retain: selected("retain"), remaining: selected("return"), note });
      if (seq.current === n) {
        editing.current = "";
        setWork(value.current);
        setChoices({}); setNote("");
        onChange?.();
      }
    } catch (e) {
      if (seq.current === n) {
        setError((e instanceof Error ? e.message : "操作结果未确认") + "，请核对最新进度");
        setRevision((r) => r + 1);
      }
    } finally { submitting.current = false; setBusy(false); }
  }
  const latest = work?.executions[0];
  return <section className="work-progress">
    {error && <p role="alert">{error} <button type="button" onClick={() => { setError(""); setRevision((r) => r + 1); }}>刷新进度</button></p>}
    {!work && !error && <span role="status">正在核对进度…</span>}
    {work && <>
      <header><strong>{work.title}</strong><span>{owners[work.state]}</span></header>
      <small>第 {work.generation} 代{latest && latest.context_epoch === work.generation && <> · {outcomes[latest.outcome || latest.state] || latest.outcome}</>}
        {work.state === "assistant" && work.next_at && <> · 下次 {new Date(work.next_at).toLocaleString()}</>}</small>
      {work.reason && <p role="alert">{work.reason}</p>}
      {work.note && <p>{work.note}</p>}
      {work.result && <p>{work.result}</p>}
      {work.calls.filter(c => c.context_epoch === work.generation && ["started","unknown"].includes(c.status)).map(c =>
        <p key={c.run_id+c.call_id}>{c.status === "started" ? "在途" : "待核实"} · {c.tool} · {c.call_id}</p>)}
      {work.done.length > 0 && <p>已完成或不再需要 · {work.done.join("、")}</p>}
      {work.retained.length > 0 && <p>仍由你处理 · {work.retained.join("、")}</p>}
      {work.state === "user" && <>
        {work.steps.filter(step => !work.done.includes(step)).map(step => <label key={step}>
          <span>{step}</span><select disabled={busy} value={choices[step] || ""} onChange={event => {
            editing.current = [item.target, work.version, work.progress_version].join("/");
            setChoices({ ...choices, [step]: event.target.value });
          }}>
            <option value="">保持现状</option><option value="done">已完成或不再需要</option>
            {!work.retained.includes(step) && <><option value="retain">我继续处理</option><option value="return">交还助理</option></>}
          </select></label>)}
        <input placeholder="补充你的进度" maxLength={2000} value={note} onChange={e => setNote(e.target.value)} />
      </>}
      <footer>
        {onDetail && <button type="button" onClick={onDetail}>查看详情</button>}
        {work.state === "assistant" && <button type="button" disabled={busy} onClick={() => void submit("take")}>我来处理</button>}
        {work.state === "verify" && <button type="button" disabled={busy} onClick={() => void submit("verify")}>重新核实</button>}
        {work.state === "user" && (Object.values(choices).includes("return")
          ? <button type="button" disabled={busy} onClick={() => void submit("return")}>只交还选中步骤</button>
          : <button type="button" disabled={busy} onClick={() => void submit("progress")}>记录进度</button>)}
      </footer>
    </>}
  </section>;
}
