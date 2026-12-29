import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { ArrowLeft, RefreshCw } from "lucide-react";
import { desktopConnected } from "./desktop/transport";
import { ApiError, archiveBackgroundJob, getBackgroundExecution, getBackgroundJob, getSession, listBackgroundExecutions, listWorkHistory, stopBackgroundJob, updateBackgroundJob } from "./api";
import { WorkProgress } from "./WorkProgress";
import { WorkReferences } from "./WorkDetail";
import { BackgroundExecutionControls, executionStatus } from "./BackgroundExecutionControls";
import type { BackgroundExecution, BackgroundJobDetail as JobDetail, WorkTarget, WorkRecord } from "./types";

const lifecycleLabels = { active: "安排中", stopped: "已停止安排", finished: "已完成", expired: "已过期", archived: "已归档" } as const;
function scheduleLabel(schedule: JobDetail["job"]["schedule"]): string {
  if (schedule.kind === "immediate") return "立即执行";
  if (schedule.kind === "at") return `单次执行：${new Date(schedule.at).toLocaleString("zh-CN")}`;
  if (schedule.kind === "daily") return `每天 ${schedule.local_time} · ${schedule.timezone}`;
  if (schedule.kind === "weekly") return `每周 ${schedule.weekdays.map((day) => ["周一", "周二", "周三", "周四", "周五", "周六", "周日"][day]).join("、")} ${schedule.local_time} · ${schedule.timezone}`;
  if (schedule.kind === "monthly") return `每月 ${schedule.day} 日 ${schedule.local_time} · ${schedule.timezone}`;
  return `每年 ${schedule.month} 月 ${schedule.day} 日 ${schedule.local_time} · ${schedule.timezone}`;
}

export function BackgroundTaskDetail({ jobId, executionId, backLabel, onBack, onSelectExecution, onOpenTask, onOpenNavigation, onOpenSourceSession, onWork }: {
  backLabel?: string;
  onWork?: (ref: WorkTarget) => void;
  jobId: string; executionId: string | null; onBack: () => void; onSelectExecution: (id: string | null) => void; onOpenTask: (id: string) => void; onOpenNavigation: () => void; onOpenSourceSession: (id: string) => void;
}) {
  const desktop = desktopConnected();
  const executionPane = useRef<HTMLDivElement>(null);
  const selection = useRef({ jobId, executionId, located: false });
  const [detail, setDetail] = useState<JobDetail | null>(null);
  const [execution, setExecution] = useState<BackgroundExecution | null>(null);
  const [history, setHistory] = useState<BackgroundExecution[]>([]);
  const [historyCursor, setHistoryCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadingMoreHistory, setLoadingMoreHistory] = useState(false);
  const [error, setError] = useState("");
  const [executionMismatch, setExecutionMismatch] = useState(false);
  const [busy, setBusy] = useState(false);
  const [retry, setRetry] = useState<{ label: string; send: () => Promise<unknown> } | null>(null);
  const [notice, setNotice] = useState("");
  const requestSequence = useRef(0);
  const refreshController = useRef<AbortController | null>(null);
  const historyPagesLoaded = useRef(1);
  const historyCursorRef = useRef<string | null>(null);
  const historyPageSequence = useRef(0);
  const historyPageController = useRef<AbortController | null>(null);
  const loadingMoreHistoryRef = useRef(false);

  const discardUnavailable = useCallback((reason: unknown) => {
    if (!(reason instanceof ApiError) || ![401, 403, 404].includes(reason.status)) return false;
    // 历史列表和委托摘要也可能含有执行正文。访问失效后同时移除所有旧入口。
    setDetail(null); setExecution(null); setHistory([]); setHistoryCursor(null);
    historyCursorRef.current = null; historyPagesLoaded.current = 1;
    setNotice(""); setRetry(null); setExecutionMismatch(false);
    return true;
  }, []);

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
        const nextExecution = await getBackgroundExecution(selectedId, controller.signal);
        if (controller.signal.aborted || sequence !== requestSequence.current) return;
        if (nextExecution.id !== selectedId || nextExecution.job_id !== jobId) {
          setExecution(null);
          setExecutionMismatch(true);
          setError("所选执行记录不属于当前后台任务，已阻止显示和控制。");
        } else {
          setExecutionMismatch(false);
          setExecution((current) => newerExecution(current, nextExecution));
        }
      } else { setExecution(null); setExecutionMismatch(false); }
    } catch (reason) {
      if (!controller.signal.aborted && sequence === requestSequence.current) {
        discardUnavailable(reason);
        setError(reason instanceof Error ? reason.message : "读取后台任务详情失败");
      }
    } finally {
      signal?.removeEventListener("abort", abortFromSignal);
      if (refreshController.current === controller) {
        refreshController.current = null;
        if (!controller.signal.aborted && sequence === requestSequence.current) setLoading(false);
      }
    }
  }, [discardUnavailable, executionId, jobId]);

  useLayoutEffect(() => {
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

  useEffect(() => {
    if (selection.current.jobId === jobId && selection.current.executionId === executionId) return;
    selection.current = { jobId, executionId, located: false };
    setExecution(null);
    setExecutionMismatch(false);
  }, [executionId, jobId]);
  useEffect(() => {
    if (!desktop || !executionId || execution?.id !== executionId || selection.current.located) return;
    selection.current.located = true;
    executionPane.current?.scrollIntoView({ block: "start" });
    executionPane.current?.focus({ preventScroll: true });
  }, [desktop, executionId, execution?.id]);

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
    } catch (reason) {
      if (!controller.signal.aborted && sequence === historyPageSequence.current) {
        discardUnavailable(reason);
        setError(reason instanceof Error ? reason.message : "读取更早执行记录失败");
      }
    }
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
      setNotice(`${label}请求已保存。`);
      await refresh(undefined, true);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : `${label}失败`);
      if (!discardUnavailable(reason)) setRetry({ label, send });
    } finally { setBusy(false); }
  }

  const back = <><button className="menu-button" type="button" onClick={onOpenNavigation}>☰</button>
    <button type="button" onClick={onBack}>{desktop && <ArrowLeft size={16} aria-hidden />}{backLabel || "返回后台任务"}</button></>;
  if (loading && (desktop || !detail)) return <section className="background-detail"><header className="background-detail__header">{back}<p role="status">正在读取后台任务…</p></header></section>;
  if (!detail) return <section className="background-detail"><header className="background-detail__header">{back}</header>
    <p role="alert">{error || "后台任务不存在或已删除"}</p>
    <button type="button" onClick={() => void refresh()}>重试</button>
    {executionId && <button type="button" onClick={() => onSelectExecution(null)}>跟随最新执行</button>}
  </section>;
  const job = detail.job;
  const selectedId = executionId || detail.latest_execution?.id;
  const archiveAllowed = ["stopped", "finished", "expired"].includes(job.lifecycle) && !job.blocked_execution_id && (!detail.latest_execution || detail.latest_execution.state === "settled");
  const executionSelectionPending = Boolean(executionId && !executionMismatch && execution?.id !== executionId && !history.some((item) => item.id === executionId && item.job_id === jobId));
  const controlsDisabled = busy || executionMismatch || executionSelectionPending || (desktop && loading);
  const sourceLabel = job.source.entry === "assistant" ? "个人助理" : job.source.entry === "workbench" ? "工作台" : "网页";
  const request = (action: (requestId: string) => Promise<unknown>) => { const requestId = crypto.randomUUID(); return () => action(requestId); };
  const historyList = <section className="background-detail__history">
    <h2>执行历史</h2>
    {desktop && executionId && <button type="button" onClick={() => onSelectExecution(null)}>跟随最新执行</button>}
    {history.map((item) => <button className="background-detail__history-item" type="button" key={item.id}
      aria-current={selectedId === item.id} onClick={() => {
        if (desktop && executionId === item.id) {
          executionPane.current?.scrollIntoView({ block: "start" });
          executionPane.current?.focus({ preventScroll: true });
        } else onSelectExecution(item.id);
      }}>
      <span>{item.created_at ? new Date(item.created_at).toLocaleString("zh-CN") : item.id}</span>
      <span>{executionStatus(execution?.id === item.id && execution.job_id === jobId ? newerExecution(item, execution) : item)}</span>
    </button>)}
    {historyCursor && <button type="button" disabled={loadingMoreHistory} onClick={() => void loadOlder()}>{loadingMoreHistory ? "正在加载…" : "加载更早执行"}</button>}
    {!history.length && <p>暂无执行记录</p>}
  </section>;
  const current = execution && execution.job_id === jobId && execution.id === selectedId;
  const links = current && onWork && <ExecutionLinks key={`links:${execution.id}`} execution={execution} onWork={onWork} onOpenTask={onOpenTask} onSelectExecution={onSelectExecution} />;
  const selectedExecution = current && <>
    {!desktop && links}
    <BackgroundExecutionControls key={execution.id} execution={execution} disabled={controlsDisabled} refresh={() => refresh(undefined, true)} />
    {desktop && links}
  </>;

  const management = <div className="background-detail__actions">
      <label>通知方式<select value={job.notification_mode} disabled={controlsDisabled} onChange={(event) => void perform("通知方式更新", request((requestId) => updateBackgroundJob(job.id, job.version, requestId, { notification_mode: event.target.value as "each" | "silent" })))}><option value="each">每次通知</option><option value="silent">仅保留站内记录</option></select></label>
      {job.lifecycle === "active" && <button type="button" disabled={controlsDisabled} onClick={() => void perform("停止未来安排", request((requestId) => stopBackgroundJob(job.id, job.version, requestId)))}>停止未来安排</button>}
      {job.lifecycle !== "archived" && <button type="button" disabled={controlsDisabled || !archiveAllowed} onClick={() => void perform("归档", request((requestId) => archiveBackgroundJob(job.id, job.version, requestId)))}>归档</button>}
    </div>;
  const schedule = <p>{!desktop && "安排："}{scheduleLabel(job.schedule)}{job.next_fire_at ? ` · 下次：${new Date(job.next_fire_at).toLocaleString("zh-CN")}` : ""}</p>;
  const description = <>
    <WorkProgress key={job.id} item={{ kind: "job", target: job.id }} onChange={() => void refresh(undefined, true)} />
    <section><h2>工作内容</h2><p>{job.objective}</p>{!desktop && schedule}{job.instructions && <div><h3>执行说明</h3><p className="background-detail__pre-wrap">{job.instructions}</p></div>}{job.expected_output && <p><strong>交付要求：</strong>{job.expected_output}</p>}{job.constraints.length > 0 && <div><h3>约束</h3><ul>{job.constraints.map((item, index) => <li key={index}>{item}</li>)}</ul></div>}
      {job.input_refs.length > 0 && <div><h3>资料</h3><ul>{job.input_refs.map((item, index) => <li key={`${item.kind}:${item.value}:${index}`}>{item.label || item.value} <small>({item.kind})</small></li>)}</ul></div>}
    </section>
    <section><h2>{desktop ? "委托来源" : "来源与关联"}</h2><p>来源：{sourceLabel}{job.source.session_id ? ` · 会话 ${job.source.session_id}` : ""}{job.source.run_id ? ` · 运行 ${job.source.run_id}` : ""}{job.source.call_id ? ` · 调用 ${job.source.call_id}` : ""}</p>{job.source.session_id && <SourceSessionStatus sessionId={job.source.session_id} onOpen={() => onOpenSourceSession(job.source.session_id!)} />}{job.task_id ? detail.task_title ? <p>关联事务：<button type="button" onClick={() => onOpenTask(job.task_id!)}>{detail.task_title}</button></p> : <p>关联事务已删除</p> : !desktop && <p>未关联事务</p>}</section>
  </>;

  return <section className="background-detail">
    <header className="background-detail__header">{back}<div><h1 title={job.title}>{job.title}</h1>{!desktop && <p>{lifecycleLabels[job.lifecycle]} · {job.notification_mode === "each" ? "每次通知" : "静默通知"}</p>}</div>
      <button type="button" onClick={() => void refresh(undefined, true)} disabled={loading} aria-label="刷新" title="刷新委托">
        {desktop ? <RefreshCw size={16} aria-hidden /> : "刷新"}
      </button>
    </header>
    {error && <p className="background-detail__error" role="alert">{error}{retry && <button type="button" disabled={busy} onClick={() => void perform(retry.label, retry.send)}>重试本次请求</button>}<button type="button" onClick={() => void refresh(undefined, true)}>重新读取</button></p>}
    {notice && <p role="status">{notice}</p>}
    {desktop ? <>
      <div className="desk-executions">
        <div className="desk-execution" tabIndex={-1} ref={executionPane}>
          {selectedExecution || (!error && <p>暂无本次执行详情</p>)}
        </div>
        {(history.length > 0 || executionId) && historyList}
      </div>
      <section className="desk-job-schedule">
        <h2>委托安排 · {lifecycleLabels[job.lifecycle]}</h2>
        {schedule}
        <details><summary>管理委托</summary>{management}</details>
      </section>
      {description}
    </> : <>{management}{description}{historyList}{selectedExecution}</>}
  </section>;
}

function ExecutionLinks({ execution, onWork, onOpenTask, onSelectExecution }: {
  execution: BackgroundExecution; onWork: (ref: WorkTarget) => void;
  onOpenTask: (id: string) => void; onSelectExecution: (id: string | null) => void;
}) {
  const [row, setRow] = useState<WorkRecord | null>(null);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  const { id, job_id } = execution;
  useEffect(() => {
    const controller = new AbortController();
    void listWorkHistory("job", job_id, { execution_id: id }, undefined, controller.signal).then((page) => {
      if (controller.signal.aborted) return;
      const selected = page.items.find((item) => item.job_id === job_id && item.execution_id === id);
      if (!selected) throw new Error("没有找到本轮的归属记录。");
      setRow(selected); setError("");
    }).catch((reason) => {
      if (!controller.signal.aborted) { setRow(null); setError(reason instanceof Error ? reason.message : "读取归属失败"); }
    });
    return () => controller.abort();
  }, [id, job_id, revision]);
  return <section><div className="work-row"><h2>{desktopConnected() ? "本次执行的关联" : "本轮归属"}</h2>
    <button type="button" onClick={() => setRevision((value) => value + 1)}>刷新归属</button></div>
    {error && <p role="alert">{error}</p>}
    {row && <WorkReferences refs={row} current={{ kind: "job", id: job_id }} onOpenTask={onOpenTask}
      onWork={onWork} onSelect={(_, executionId) => onSelectExecution(executionId)} />}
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
