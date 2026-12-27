import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, backgroundArtifactDownloadUrl, cancelBackgroundExecution, decideBackgroundApproval, getBackgroundExecution, resumeBackgroundExecution } from "./api";
import { RunDiagnosticLink } from "./OperationsLink";
import { desktopConnected } from "./desktop/transport";
import { FileDown } from "lucide-react";
import { Dialog } from "./Dialog";
import { MessageContent } from "./MessageContent";
import type { BackgroundControlReceipt, BackgroundExecution } from "./types";
import "./background-workspace.css";

const receiptLabels = {
  pending: "控制请求已受理，等待处理", claimed: "控制请求处理中", applied: "运行已接收请求，请查看实际进展",
  stale: "控制请求已失效", failed: "控制请求处理失败",
};

export function BackgroundExecutionDialog({ executionId, onClose }: { executionId: string; onClose: () => void }) {
  const [execution, setExecution] = useState<BackgroundExecution | null>(null);
  const [error, setError] = useState("");
  const request = useRef<AbortController | null>(null);
  const refresh = useCallback(async () => {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    try {
      const current = await getBackgroundExecution(executionId, controller.signal);
      if (controller.signal.aborted) return;
      if (current.id !== executionId) throw new Error("执行详情与当前选择不一致。");
      setExecution(current);
      setError("");
    } catch (reason) {
      if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : "执行详情读取失败");
    } finally {
      if (request.current === controller) request.current = null;
    }
  }, [executionId]);
  useEffect(() => {
    void refresh();
    return () => request.current?.abort();
  }, [refresh]);
  useEffect(() => {
    if (!execution || execution.state === "settled") return;
    const timer = window.setInterval(() => { if (!request.current) void refresh(); }, 2000);
    return () => window.clearInterval(timer);
  }, [execution?.state, refresh]);
  return <Dialog title="后台执行" className="background-control-dialog" onClose={onClose}>
    {error && <p role="alert">{error}<button type="button" onClick={() => void refresh()}>重新读取</button></p>}
    {!error && !execution && <p role="status">正在读取最新执行…</p>}
    {execution && <BackgroundExecutionControls execution={execution} disabled={Boolean(error)} refresh={refresh} onLeave={onClose} />}
  </Dialog>;
}

const outcomeLabels = { completed: "已完成", partial: "部分完成", failed: "失败", cancelled: "已取消", expired: "已过期", interrupted: "已中断", superseded: "已替代", needs_attention: "需要关注" } as const;
export function executionStatus(execution: BackgroundExecution): string {
  if (execution.state === "settled") return outcomeLabels[execution.outcome || "failed"];
  if (execution.state === "queued") return "排队中";
  if (execution.state === "preparing") return "准备中";
  if (execution.control_status === "cancelling" || execution.cancel_requested_at) return "正在停止";
  if (execution.approval_id || execution.controls?.some((item) => item.action === "approval")) return "等待审批";
  if (execution.controls?.some((item) => item.action === "resume")) return "执行已中断，等待处理";
  const state = execution.run_state as { mode?: { type: string; reason?: string } } | null | undefined;
  if (state?.mode?.type === "suspended") return state.mode.reason === "delegation" ? "等待子任务" : "等待处理";
  if (execution.control_status === "recoverable") return "执行已中断，等待处理";
  return "运行中";
}

export function BackgroundExecutionControls({ execution, disabled, refresh, onLeave }: {
  execution: BackgroundExecution; disabled: boolean; refresh: () => Promise<void>; onLeave?: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [error, setError] = useState("");
  const [receipt, setReceipt] = useState<{ previous: string | undefined; value: BackgroundControlReceipt } | null>(null);
  const [stale, setStale] = useState<BackgroundExecution | null>(null);
  const retry = useRef<{ key: string; id: string } | null>(null);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  const last = receipt && receipt.previous === execution.last_control?.request_id ? receipt.value : execution.last_control;
  const cancelled = stopping || Boolean(execution.cancel_requested_at) || execution.control_status === "cancelling";
  const active = execution.state !== "settled";
  async function submit(key: string, send: (id: string) => Promise<BackgroundControlReceipt | { status: "requested" | "already_terminal" }>) {
    if (busy || disabled || cancelled || !active) return;
    setBusy(true);
    setError("");
    if (retry.current?.key !== key) retry.current = { key, id: crypto.randomUUID() };
    try {
      const result = await send(retry.current.id);
      if (!mounted.current) return;
      retry.current = null;
      if ("request_id" in result) setReceipt({ previous: execution.last_control?.request_id, value: result });
      else setStopping(result.status === "requested");
      await refresh();
    } catch (reason) {
      if (!mounted.current) return;
      if (reason instanceof ApiError && reason.status === 409) {
        retry.current = null;
        setStale(execution);
        setError(`操作冲突，请核对刷新后的执行状态。 ${reason.message}`);
        await refresh();
      } else setError(reason instanceof Error ? reason.message : "控制请求失败");
    } finally { setBusy(false); }
  }
  const status = executionStatus(execution);
  const completionLabel = execution.result?.completion === "completed" ? "执行者报告已完成" : execution.result?.completion === "partial" ? "执行者报告部分完成" : execution.result?.completion === "blocked" ? "执行者报告受阻" : null;
  const desktop = desktopConnected();
  const confirmed = execution.outcome === "completed" && execution.result?.completion === "completed";
  const completion = completionLabel && <p>{completionLabel}{execution.result?.made_progress ? " · 已记录进展" : ""}</p>;
  const at = execution.settled_at || execution.created_at;
  const info = <><p>触发：{execution.trigger_kind} · 创建于 {new Date(execution.created_at).toLocaleString("zh-CN")}</p>{execution.started_at && <p>开始：{new Date(execution.started_at).toLocaleString("zh-CN")}</p>}{execution.settled_at && <p>结束：{new Date(execution.settled_at).toLocaleString("zh-CN")}</p>}{execution.effective_deadline && <p>有效截止：{new Date(execution.effective_deadline).toLocaleString("zh-CN")}</p>}{execution.stop_reason && <p>停止原因：{execution.stop_reason}</p>}{execution.run_id && <p>运行 ID：{execution.run_id}</p>}{execution.child_run_ids.length > 0 && <p>子运行：{execution.child_run_ids.join("、")}</p>}{execution.previous_execution_id && <p>延续上次执行：{execution.previous_execution_id}</p>}</>;
  const artifacts = execution.artifacts.length > 0 && <div className="background-execution__artifacts">
    {!desktop && <h3>已登记文件</h3>}
    <ul>{execution.artifacts.map((artifact) => {
      const meta = `${artifact.size_bytes.toLocaleString("zh-CN")} 字节 · ${artifact.mime_type}`;
      return <li key={artifact.id}><a href={backgroundArtifactDownloadUrl(artifact.id)} title={desktop ? meta : undefined}>
        {desktop && <FileDown size={16} aria-hidden />}{artifact.display_name}
      </a>{!desktop && " · " + meta}</li>;
    })}</ul>
  </div>;
  return <section className="background-execution">
    <h2>{desktop && execution.result ? "本次结果" : "本次执行"} · {status}</h2>
    {desktop ? <time dateTime={at}>{new Date(at).toLocaleString("zh-CN", { dateStyle: "medium", timeStyle: "short" })}</time> : info}
    {!desktop || !confirmed ? completion : null}
    {execution.error_message && <p className="background-detail__error">{execution.error_code ? `${execution.error_code}：` : ""}{execution.error_message}</p>}
    {execution.run_id && !disabled && <RunDiagnosticLink runId={execution.run_id} onLeave={onLeave} />}
    {execution.result && <div className="background-execution__result">{!desktop && <h3>结果</h3>}<MessageContent content={execution.result.answer} />{execution.result.completed_items.length > 0 && <ListSection title="已完成" items={execution.result.completed_items} />}{execution.result.remaining_items.length > 0 && <ListSection title="待完成" items={execution.result.remaining_items} />}{execution.result.conclusions.length > 0 && <ListSection title="结论" items={execution.result.conclusions} />}</div>}
    {desktop && artifacts}
    {execution.control_reason && execution.control_reason !== execution.error_message && <p>{execution.control_reason}</p>}
    {last && <p role="status">{receiptLabels[last.status]}{last.reason && ` · ${last.reason}`}</p>}
    {error && <p className="background-detail__error" role="alert">{error}</p>}
    {active && !cancelled && execution.controls?.map((control) => {
      const version = control.target_version;
      const expired = control.expires_at !== null && Date.parse(control.expires_at) <= Date.now();
      const locked = disabled || busy || expired || stale === execution || last?.status === "pending" || last?.status === "claimed";
      return <section key={version} className="background-execution__control">
        <h3>{control.action === "approval" ? "本次操作需要审批" : "可以继续执行"}</h3>
        <p>{control.summary}</p>
        <p>运行 ID：{control.run_id}</p>
        {control.expires_at && <p>{expired ? "已过期" : "有效至"} {new Date(control.expires_at).toLocaleString("zh-CN")}</p>}
        {control.action === "approval" ? <>
          {control.target_path && <p>目标文件：{control.target_path}</p>}
          {control.preview?.trim()
            ? <><h4>{control.summary.includes("builtin.sandbox.") ? "沙箱授权范围" : "操作详情"}</h4><pre>{control.preview}</pre></>
            : <p role="alert">缺少操作详情，请刷新后核对或拒绝本次申请。</p>}
          <div className="background-detail__actions">
            <button type="button" disabled={locked || !control.preview?.trim()} onClick={() => void submit(`approve:${version}`, (id) => decideBackgroundApproval(execution.id, control.approval_id, id, true, version))}>批准本次</button>
            <button type="button" disabled={locked} onClick={() => void submit(`reject:${version}`, (id) => decideBackgroundApproval(execution.id, control.approval_id, id, false, version))}>拒绝</button>
          </div>
        </> : <button type="button" disabled={locked} onClick={() => void submit(`resume:${version}`, (id) => resumeBackgroundExecution(execution.id, id, version))}>继续执行</button>}
      </section>;
    })}
    {active && stopping && <p role="status">停止请求已登记，正在等待执行事实更新。</p>}
    {active && <div className="background-detail__actions"><button type="button" disabled={disabled || busy || cancelled} onClick={() => void submit("cancel", (id) => cancelBackgroundExecution(execution.id, id))}>{cancelled ? "正在停止本次执行…" : "停止本次执行"}</button></div>}
    {!execution.result && execution.raw_final_text && <details><summary>查看无法解析的原始最终文本</summary><pre>{execution.raw_final_text}</pre></details>}
    {!desktop && artifacts}
    {desktop && <details className="desk-execution-info"><summary>执行信息</summary>{confirmed && completion}{info}</details>}
    {execution.run_state != null && <details><summary>运行状态投影</summary><pre>{JSON.stringify(execution.run_state, null, 2)}</pre></details>}
  </section>;
}
function ListSection({ title, items }: { title: string; items: string[] }) { return <section><h4>{title}</h4><ul>{items.map((item, index) => <li key={`${index}:${item}`}>{item}</li>)}</ul></section>; }
