import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, archiveBackgroundJob, backgroundArtifactDownloadUrl, cancelBackgroundExecution, getBackgroundExecution, getBackgroundJob, getSession, listBackgroundExecutions, stopBackgroundJob, updateBackgroundJob } from "./api";
import { MessageContent } from "./MessageContent";
import type { BackgroundExecution, BackgroundJobDetail as JobDetail } from "./types";

const lifecycleLabels = { active: "安排中", stopped: "已停止安排", finished: "已完成", expired: "已过期", archived: "已归档" } as const;
const outcomeLabels = { completed: "已完成", partial: "部分完成", failed: "失败", cancelled: "已取消", expired: "已过期", interrupted: "已中断", superseded: "已替代", needs_attention: "需要关注" } as const;
function scheduleLabel(schedule: JobDetail["job"]["schedule"]): string {
  if (schedule.kind === "immediate") return "立即执行";
  if (schedule.kind === "at") return `单次执行：${new Date(schedule.at).toLocaleString("zh-CN")}`;
  if (schedule.kind === "daily") return `每天 ${schedule.local_time} · ${schedule.timezone}`;
  if (schedule.kind === "weekly") return `每周 ${schedule.weekdays.map((day) => ["周一", "周二", "周三", "周四", "周五", "周六", "周日"][day]).join("、")} ${schedule.local_time} · ${schedule.timezone}`;
  if (schedule.kind === "monthly") return `每月 ${schedule.day} 日 ${schedule.local_time} · ${schedule.timezone}`;
  return `每年 ${schedule.month} 月 ${schedule.day} 日 ${schedule.local_time} · ${schedule.timezone}`;
}

export function BackgroundTaskDetail({ jobId, executionId, onBack, onSelectExecution, onOpenTask, onOpenNavigation, onOpenSourceSession }: {
  jobId: string; executionId: string | null; onBack: () => void; onSelectExecution: (id: string | null) => void; onOpenTask: (id: string) => void; onOpenNavigation: () => void; onOpenSourceSession: (id: string) => void;
}) {
  const [detail, setDetail] = useState<JobDetail | null>(null);
  const [execution, setExecution] = useState<BackgroundExecution | null>(null);
  const [history, setHistory] = useState<BackgroundExecution[]>([]);
  const [historyCursor, setHistoryCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadingMoreHistory, setLoadingMoreHistory] = useState(false);
  const [error, setError] = useState("");
  const [executionMismatch, setExecutionMismatch] = useState(false);
  const [busy, setBusy] = useState(false);
  const [stopRequested, setStopRequested] = useState(false);
  const [retry, setRetry] = useState<{ label: string; send: () => Promise<unknown> } | null>(null);
  const [notice, setNotice] = useState("");
  const requestSequence = useRef(0);
  const refreshController = useRef<AbortController | null>(null);
  const historyPagesLoaded = useRef(1);
  const historyCursorRef = useRef<string | null>(null);
  const historyPageSequence = useRef(0);
  const historyPageController = useRef<AbortController | null>(null);
  const loadingMoreHistoryRef = useRef(false);

  const refresh = useCallback(async (signal?: AbortSignal, force = false) => {
    if (refreshController.current && !signal && !force) return;
    refreshController.current?.abort();
    const controller = new AbortController();
    const abortFromSignal = () => controller.abort();
    if (signal?.aborted) controller.abort();
    else signal?.addEventListener("abort", abortFromSignal, { once: true });
    refreshController.current = controller;
    historyPageController.current?.abort();
    loadingMoreHistoryRef.current = false;
    setLoadingMoreHistory(false);
    const sequence = ++requestSequence.current;
    try {
      const [nextDetail, firstPage] = await Promise.all([
        getBackgroundJob(jobId, controller.signal),
        listBackgroundExecutions(jobId, { limit: 30 }, controller.signal),
      ]);
      if (controller.signal.aborted || sequence !== requestSequence.current) return;
      if (nextDetail.job.id !== jobId) throw new Error("后台任务响应与当前链接不匹配。");
      const nextHistory = firstPage.items.filter((item) => item.job_id === jobId);
      let nextCursor = firstPage.next_before_id;
      for (let pageIndex = 1; pageIndex < historyPagesLoaded.current && nextCursor; pageIndex += 1) {
        const page = await listBackgroundExecutions(jobId, { before_id: nextCursor, limit: 30 }, controller.signal);
        if (controller.signal.aborted || sequence !== requestSequence.current) return;
        for (const item of page.items) if (item.job_id === jobId && !nextHistory.some((entry) => entry.id === item.id)) nextHistory.push(item);
        nextCursor = page.next_before_id;
      }
      if (controller.signal.aborted || sequence !== requestSequence.current) return;
      setDetail(nextDetail);
      setHistory(nextHistory);
      setHistoryCursor(nextCursor);
      historyCursorRef.current = nextCursor;
      setError("");
      const selectedId = executionId || nextDetail.latest_execution?.id || null;
      if (selectedId) {
        const nextExecution = nextHistory.find((item) => item.id === selectedId) || await getBackgroundExecution(selectedId, controller.signal);
        if (controller.signal.aborted || sequence !== requestSequence.current) return;
        if (nextExecution.job_id !== jobId) {
          setExecution(null);
          setExecutionMismatch(true);
          setError("所选执行记录不属于当前后台任务，已阻止显示和控制。");
        } else {
          setExecutionMismatch(false);
          setExecution((current) => newerExecution(current, nextExecution));
        }
      } else { setExecution(null); setExecutionMismatch(false); }
    } catch (reason) {
      if (!controller.signal.aborted && sequence === requestSequence.current) setError(reason instanceof Error ? reason.message : "读取后台任务详情失败");
    } finally {
      signal?.removeEventListener("abort", abortFromSignal);
      if (refreshController.current === controller) {
        refreshController.current = null;
        if (!controller.signal.aborted && sequence === requestSequence.current) setLoading(false);
      }
    }
  }, [executionId, jobId]);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    void refresh(controller.signal);
    const onFocus = () => void refresh();
    window.addEventListener("focus", onFocus);
    return () => { controller.abort(); requestSequence.current += 1; window.removeEventListener("focus", onFocus); };
  }, [refresh]);
  useEffect(() => () => { requestSequence.current += 1; refreshController.current?.abort(); historyPageController.current?.abort(); }, []);

  const hasActiveExecution = Boolean(
    execution?.state !== "settled" && execution
    || history.some((item) => item.state !== "settled")
    || detail?.latest_execution && detail.latest_execution.state !== "settled",
  );
  const pollingInterval = hasActiveExecution ? 2000 : detail?.job.lifecycle === "active" ? 5000 : null;
  useEffect(() => {
    if (pollingInterval === null) return;
    const timer = window.setInterval(() => void refresh(), pollingInterval);
    return () => window.clearInterval(timer);
  }, [pollingInterval, refresh]);

  useEffect(() => { setExecution(null); setExecutionMismatch(false); }, [executionId, jobId]);
  useEffect(() => { setStopRequested(false); }, [execution?.id, jobId]);

  async function loadOlder() {
    if (!historyCursor || loadingMoreHistoryRef.current) return;
    const cursor = historyCursor;
    const sequence = ++historyPageSequence.current;
    const controller = new AbortController();
    historyPageController.current?.abort();
    historyPageController.current = controller;
    loadingMoreHistoryRef.current = true;
    setLoadingMoreHistory(true);
    try {
      const page = await listBackgroundExecutions(jobId, { before_id: cursor, limit: 30 }, controller.signal);
      if (controller.signal.aborted || sequence !== historyPageSequence.current || historyCursorRef.current !== cursor) return;
      setHistory((current) => [...current, ...page.items.filter((item) => item.job_id === jobId && !current.some((entry) => entry.id === item.id))]);
      historyPagesLoaded.current += 1;
      setHistoryCursor(page.next_before_id);
      historyCursorRef.current = page.next_before_id;
    } catch (reason) { if (!controller.signal.aborted && sequence === historyPageSequence.current) setError(reason instanceof Error ? reason.message : "读取更早执行记录失败"); }
    finally {
      if (sequence === historyPageSequence.current) { historyPageController.current = null; loadingMoreHistoryRef.current = false; setLoadingMoreHistory(false); }
    }
  }

  async function perform(label: string, send: () => Promise<unknown>) {
    if (busy) return;
    setBusy(true); setError(""); setNotice("");
    try {
      await send();
      setRetry(null);
      setNotice(label === "停止本次执行" ? "停止请求已登记，正在等待执行事实更新。" : `${label}请求已保存。`);
      await refresh(undefined, true);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : `${label}失败`);
      setRetry({ label, send });
    } finally { setBusy(false); }
  }

  if (loading && !detail) return <section className="background-detail"><header className="background-detail__header"><button className="menu-button" type="button" onClick={onOpenNavigation}>☰</button><button type="button" onClick={onBack}>返回后台任务</button><p role="status">正在读取后台任务…</p></header></section>;
  if (!detail) return <section className="background-detail"><header className="background-detail__header"><button className="menu-button" type="button" onClick={onOpenNavigation}>☰</button><button type="button" onClick={onBack}>返回后台任务</button></header><p role="alert">{error || "后台任务不存在或已删除"}</p><button type="button" onClick={() => void refresh()}>重试</button></section>;
  const job = detail.job;
  const currentExecution = execution && execution.job_id === jobId && (!executionId || execution.id === executionId) ? execution : executionId ? history.find((item) => item.id === executionId && item.job_id === jobId) || null : history.find((item) => item.id === detail.latest_execution?.id && item.job_id === jobId) || null;
  const activeExecution = currentExecution && currentExecution.state !== "settled";
  const archiveAllowed = ["stopped", "finished", "expired"].includes(job.lifecycle) && !job.blocked_execution_id && (!detail.latest_execution || detail.latest_execution.state === "settled");
  const executionSelectionPending = Boolean(executionId && !executionMismatch && execution?.id !== executionId && !history.some((item) => item.id === executionId && item.job_id === jobId));
  const controlsDisabled = busy || executionMismatch || executionSelectionPending;
  const sourceLabel = job.source.entry === "assistant" ? "个人助理" : job.source.entry === "workbench" ? "工作台" : "网页";
  const request = (action: (requestId: string) => Promise<unknown>) => { const requestId = crypto.randomUUID(); return () => action(requestId); };

  return <section className="background-detail">
    <header className="background-detail__header"><button className="menu-button" type="button" onClick={onOpenNavigation}>☰</button><button type="button" onClick={onBack}>返回后台任务</button><div><h1>{job.title}</h1><p>{lifecycleLabels[job.lifecycle]} · {job.notification_mode === "each" ? "每次通知" : "静默通知"}</p></div><button type="button" onClick={() => void refresh(undefined, true)} disabled={loading}>刷新</button></header>
    {error && <p className="background-detail__error" role="alert">{error}{retry && <button type="button" disabled={busy} onClick={() => void perform(retry.label, retry.send)}>重试本次请求</button>}<button type="button" onClick={() => void refresh(undefined, true)}>重新读取</button></p>}
    {notice && <p role="status">{notice}</p>}
    <div className="background-detail__actions">
      <label>通知方式<select value={job.notification_mode} disabled={controlsDisabled} onChange={(event) => void perform("通知方式更新", request((requestId) => updateBackgroundJob(job.id, job.version, requestId, { notification_mode: event.target.value as "each" | "silent" })))}><option value="each">每次通知</option><option value="silent">仅保留站内记录</option></select></label>
      {job.lifecycle === "active" && <button type="button" disabled={controlsDisabled} onClick={() => void perform("停止未来安排", request((requestId) => stopBackgroundJob(job.id, job.version, requestId)))}>停止未来安排</button>}
      {activeExecution && execution && <button type="button" disabled={controlsDisabled || stopRequested || Boolean(execution.cancel_requested_at)} onClick={() => void perform("停止本次执行", request(async (requestId) => { const receipt = await cancelBackgroundExecution(execution.id, requestId); setStopRequested(true); return receipt; }))}>{stopRequested || execution.cancel_requested_at ? "正在停止本次执行…" : "停止本次执行"}</button>}
      {job.lifecycle !== "archived" && <button type="button" disabled={controlsDisabled || !archiveAllowed} onClick={() => void perform("归档", request((requestId) => archiveBackgroundJob(job.id, job.version, requestId)))}>归档</button>}
    </div>
    <section><h2>工作内容</h2><p>{job.objective}</p><p>安排：{scheduleLabel(job.schedule)}{job.next_fire_at ? ` · 下次：${new Date(job.next_fire_at).toLocaleString("zh-CN")}` : ""}</p>{job.instructions && <div><h3>执行说明</h3><p className="background-detail__pre-wrap">{job.instructions}</p></div>}{job.expected_output && <p><strong>交付要求：</strong>{job.expected_output}</p>}{job.constraints.length > 0 && <div><h3>约束</h3><ul>{job.constraints.map((item, index) => <li key={index}>{item}</li>)}</ul></div>}
      {job.input_refs.length > 0 && <div><h3>资料</h3><ul>{job.input_refs.map((item, index) => <li key={`${item.kind}:${item.value}:${index}`}>{item.label || item.value} <small>({item.kind})</small></li>)}</ul></div>}
    </section>
    <section><h2>来源与关联</h2><p>来源：{sourceLabel}{job.source.session_id ? ` · 会话 ${job.source.session_id}` : ""}{job.source.run_id ? ` · 运行 ${job.source.run_id}` : ""}{job.source.call_id ? ` · 调用 ${job.source.call_id}` : ""}</p>{job.source.session_id && <SourceSessionStatus sessionId={job.source.session_id} onOpen={() => onOpenSourceSession(job.source.session_id!)} />}{job.task_id ? detail.task_title ? <p>关联事务：<button type="button" onClick={() => onOpenTask(job.task_id!)}>{detail.task_title}</button></p> : <p>关联事务已删除</p> : <p>未关联事务</p>}</section>
    <section><h2>执行历史</h2>{history.map((item) => <button className="background-detail__history-item" type="button" key={item.id} aria-current={(executionId || detail.latest_execution?.id) === item.id} onClick={() => onSelectExecution(item.id)}><span>{item.created_at ? new Date(item.created_at).toLocaleString("zh-CN") : item.id}</span><span>{executionStatus(item)}</span></button>)}{historyCursor && <button type="button" disabled={loadingMoreHistory} onClick={() => void loadOlder()}>{loadingMoreHistory ? "正在加载…" : "加载更早执行"}</button>}{!history.length && <p>暂无执行记录</p>}</section>
    {currentExecution && <ExecutionView execution={currentExecution} />}
  </section>;
}

function newerExecution(current: BackgroundExecution | null, incoming: BackgroundExecution): BackgroundExecution {
  if (!current || current.id !== incoming.id) return incoming;
  if (current.state === "settled" && incoming.state !== "settled") return current;
  return new Date(incoming.updated_at).getTime() >= new Date(current.updated_at).getTime() ? incoming : current;
}

function SourceSessionStatus({ sessionId, onOpen }: { sessionId: string; onOpen: () => void }) {
  const [state, setState] = useState<"loading" | "available" | "deleted" | "error">("loading");
  useEffect(() => {
    let active = true;
    void getSession(sessionId).then(() => { if (active) setState("available"); }).catch((error: unknown) => { if (active) setState(error instanceof ApiError && error.status === 404 ? "deleted" : "error"); });
    return () => { active = false; };
  }, [sessionId]);
  return state === "deleted" ? <p>来源已删除</p> : state === "error" ? <p>暂时无法确认来源会话</p> : state === "available" ? <p><button type="button" onClick={onOpen}>打开来源会话</button></p> : <p role="status">正在检查来源会话…</p>;
}

function executionStatus(execution: BackgroundExecution): string {
  if (execution.state === "settled") return outcomeLabels[execution.outcome || "failed"];
  if (execution.state === "queued") return "排队中";
  if (execution.state === "preparing") return "准备中";
  if (execution.control_status === "cancelling" || execution.cancel_requested_at) return "正在停止";
  if (execution.approval_id) return "等待审批";
  const state = execution.run_state as { mode?: { type: string; reason?: string } } | null | undefined;
  if (state?.mode?.type === "suspended") return state.mode.reason === "delegation" ? "等待子任务" : "等待处理";
  if (execution.control_status === "recoverable") return "执行已中断，等待处理";
  return "运行中";
}

function ExecutionView({ execution }: { execution: BackgroundExecution }) {
  const status = executionStatus(execution);
  const completionLabel = execution.result?.completion === "completed" ? "执行者报告已完成" : execution.result?.completion === "partial" ? "执行者报告部分完成" : execution.result?.completion === "blocked" ? "执行者报告受阻" : null;
  return <section className="background-execution"><h2>本次执行 · {status}</h2><p>触发：{execution.trigger_kind} · 创建于 {new Date(execution.created_at).toLocaleString("zh-CN")}</p>{execution.started_at && <p>开始：{new Date(execution.started_at).toLocaleString("zh-CN")}</p>}{execution.settled_at && <p>结束：{new Date(execution.settled_at).toLocaleString("zh-CN")}</p>}{execution.effective_deadline && <p>有效截止：{new Date(execution.effective_deadline).toLocaleString("zh-CN")}</p>}{execution.stop_reason && <p>停止原因：{execution.stop_reason}</p>}{execution.run_id && <p>运行 ID：{execution.run_id}</p>}{execution.child_run_ids.length > 0 && <p>子运行：{execution.child_run_ids.join("、")}</p>}{execution.previous_execution_id && <p>延续上次执行：{execution.previous_execution_id}</p>}{execution.approval_id && <p role="status">需要审批。本期可停止此执行，审批与续跑能力后续提供。</p>}{completionLabel && <p>{completionLabel}{execution.result?.made_progress ? " · 已记录进展" : ""}</p>}{execution.error_message && <p className="background-detail__error">{execution.error_code ? `${execution.error_code}：` : ""}{execution.error_message}</p>}
    {execution.result && <div className="background-execution__result"><h3>结果</h3><MessageContent content={execution.result.answer} />{execution.result.completed_items.length > 0 && <ListSection title="已完成" items={execution.result.completed_items} />}{execution.result.remaining_items.length > 0 && <ListSection title="待完成" items={execution.result.remaining_items} />}{execution.result.conclusions.length > 0 && <ListSection title="结论" items={execution.result.conclusions} />}</div>}
    {!execution.result && execution.raw_final_text && <details><summary>查看无法解析的原始最终文本</summary><pre>{execution.raw_final_text}</pre></details>}
    {execution.artifacts.length > 0 && <div><h3>已登记文件</h3><ul>{execution.artifacts.map((artifact) => <li key={artifact.id}><a href={backgroundArtifactDownloadUrl(artifact.id)}>{artifact.display_name}</a> · {artifact.size_bytes.toLocaleString("zh-CN")} 字节 · {artifact.mime_type}</li>)}</ul></div>}
    {execution.run_state != null && <details><summary>运行状态投影</summary><pre>{JSON.stringify(execution.run_state, null, 2)}</pre></details>}
  </section>;
}
function ListSection({ title, items }: { title: string; items: string[] }) { return <section><h4>{title}</h4><ul>{items.map((item, index) => <li key={`${index}:${item}`}>{item}</li>)}</ul></section>; }
