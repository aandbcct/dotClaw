import { lazy, Suspense, useEffect, useRef, useState } from "react";
import "./reminder-workspace.css";
import { ApiError, getNotification, getPersonalTask, getRuntimeSettings } from "./api";
import { Dialog } from "./Dialog";
import { BackgroundTaskLinks } from "./BackgroundTasks";
import { CalendarHistory } from "./CalendarHistory";
import { CalendarPreferencesDialog } from "./CalendarPreferencesDialog";
import { CalendarReviewCard, webReviewFromError } from "./CalendarReviewCard";
import { showTime } from "./calendarTime";
import { reminderReasonLabel } from "./reminderPresentation";
import { PersonalTaskEditor } from "./PersonalTaskEditor";
import { usePersonalTasks } from "./usePersonalTasks";
import { TaskReminders } from "./TaskReminders";
import { TaskAttentions } from "./WorkDetail";
import { FollowupDetails } from "./FollowupDetails";
import type { AssistantOperationResult, CalendarDecision, CalendarSelection, CalendarReview, WorkTarget, PersonalTask, PersonalTaskFilter, PersonalTaskInput, PersonalTaskStatus, ReminderChange, ReminderRule } from "./types";

// 仅在打开日、周视图时加载网格。静态资源失效时仍可切换到原事务列表。
const CalendarView = lazy(() => import("./CalendarView").then(
  (module) => ({ default: module.CalendarView }),
  (error: Error) => ({ default: () => <p role="alert">日历加载失败，请刷新页面或切换到列表。{error.message}</p> }),
));

const labels: Record<PersonalTaskStatus, string> = { pending: "待办", in_progress: "进行中", completed: "已完成", cancelled: "已取消" };
const next: Partial<Record<PersonalTaskStatus, PersonalTaskStatus[]>> = { pending: ["in_progress", "completed", "cancelled"], in_progress: ["pending", "completed", "cancelled"], completed: ["pending"], cancelled: ["pending"] };
function reminderEffectText(changes: ReminderChange[]): string {
  const counts = { rescheduled: 0, paused: 0, cancelled: 0 };
  changes.forEach((change) => { counts[change.action] += 1; });
  return ([counts.rescheduled ? `改期 ${counts.rescheduled} 条` : "", counts.paused ? `暂停 ${counts.paused} 条` : "", counts.cancelled ? `取消 ${counts.cancelled} 条` : ""]
    .filter(Boolean).join("、"));
}
export function PersonalTasks({ onOpenNavigation, focusTaskId, focusNotificationId, refreshRevision = 0, onFocusHandled, onOpenBackground, onNavigateWork }: { onNavigateWork?: (ref: WorkTarget) => void; onOpenNavigation: () => void; focusTaskId?: string | null; focusNotificationId?: number | null; refreshRevision?: number; onFocusHandled?: () => void; onOpenBackground?: (jobId: string) => void }) {
  const tasks = usePersonalTasks(); const [editing, setEditing] = useState<PersonalTask | null | undefined>(undefined); const [deleting, setDeleting] = useState<PersonalTask | null>(null); const [actionError, setActionError] = useState(""); const [reminding, setReminding] = useState<PersonalTask | null>(null);
  const [view, setView] = useState<"week" | "day" | "list">("week");
  const [date, setDate] = useState("");
  const [interval, setIntervalDraft] = useState<CalendarSelection>();
  const [preferences, setPreferences] = useState(false);
  const [statusReview, setStatusReview] = useState<CalendarReview | null>(null);
  const [resolving, setResolving] = useState(false);
  const [opening, setOpening] = useState(false);
  const statusOperation = useRef({ target: "", id: "" });
  const priorRefreshRevision = useRef(refreshRevision);
  const [focusResult, setFocusResult] = useState<{ kind: "task" | "summary"; items: PersonalTask[]; missingIds: string[] } | null>(null);
  const [focusError, setFocusError] = useState("");
  const [focusLoading, setFocusLoading] = useState(false);
  const [focusRetry, setFocusRetry] = useState(0);
  const [focusTarget, setFocusTarget] = useState<{ taskId?: string; notificationId?: number } | null>(null);
  const [keywordDraft, setKeywordDraft] = useState("");
  const [taskSuccess, setTaskSuccess] = useState<{
    text: string; effects?: Pick<ReminderChange, "reason" | "next_fire_at">[]; impacts?: string[] | null; receipt_id?: string | null;
  } | null>(null);
  const [schedulerEnabled, setSchedulerEnabled] = useState<boolean | null>(null);
  const [schedulerStatusError, setSchedulerStatusError] = useState("");
  useEffect(() => { void getRuntimeSettings().then((settings) => setSchedulerEnabled(settings.general.scheduler_enabled)).catch((error: unknown) => setSchedulerStatusError(error instanceof Error ? error.message : "读取调度器状态失败")); }, []);
  const visibleTasks = tasks.items;
  useEffect(() => { setKeywordDraft(tasks.keyword); }, [tasks.keyword]);
  useEffect(() => {
    if (priorRefreshRevision.current === refreshRevision) return;
    priorRefreshRevision.current = refreshRevision;
    void tasks.reload(true);
  }, [refreshRevision, tasks.reload]);
  useEffect(() => { if (focusTaskId || focusNotificationId) setFocusTarget({ taskId: focusTaskId || undefined, notificationId: focusNotificationId || undefined }); }, [focusTaskId, focusNotificationId]);
  useEffect(() => {
    if (!focusTarget) return;
    let active = true;
    const kind = focusTarget.notificationId ? "summary" : "task";
    setFocusResult(null); setFocusError(""); setFocusLoading(true);
    void (async () => {
      try {
        const ids = focusTarget.notificationId
          ? [...new Set((await getNotification(focusTarget.notificationId)).members.map((member) => member.task_id))]
          : [focusTarget.taskId!];
        const results = await Promise.allSettled(ids.map((id) => getPersonalTask(id)));
        const items: PersonalTask[] = []; const missingIds: string[] = []; let failures = 0;
        results.forEach((result, index) => {
          if (result.status === "fulfilled") items.push(result.value);
          else if (result.reason instanceof ApiError && result.reason.status === 404) missingIds.push(ids[index]);
          else failures += 1;
        });
        if (active) {
          setFocusResult({ kind, items, missingIds });
          setFocusError(failures ? "部分关联事务读取失败，请重试。" : "");
        }
      } catch (error) {
        if (active) {
          setFocusResult({ kind, items: [], missingIds: [] });
          setFocusError(error instanceof Error ? `无法读取关联事务：${error.message}` : "无法读取关联事务，请重试。");
        }
      } finally {
        if (active) { setFocusLoading(false); onFocusHandled?.(); }
      }
    })();
    return () => { active = false; };
  }, [focusTarget, focusRetry, tasks.revision]);
  function closeEditor() { setEditing(undefined); setIntervalDraft(undefined); }
  function newTask(slot?: CalendarSelection) { setIntervalDraft(slot); setEditing(null); setActionError(""); }
  async function openTask(id: string) {
    if (opening) return;
    setOpening(true); setActionError("");
    try { setEditing(await getPersonalTask(id)); }
    catch (reason) { setActionError(reason instanceof Error ? reason.message : "读取日程详情失败"); }
    finally { setOpening(false); }
  }
  function resolved(result: AssistantOperationResult | PersonalTask, decision?: CalendarDecision | "reselect") {
    closeEditor(); setStatusReview(null); setActionError("");
    setTaskSuccess({
      text: decision === "abandon" ? "已放弃本次请求，原安排不变" : decision ? "日程操作已完成" : "已撤销这次安排",
      effects: "changes" in result ? result.changes : result.reminder_changes, impacts: result.impacts, receipt_id: result.receipt_id,
    });
    void tasks.reload(true);
  }
  async function save(input: PersonalTaskInput, version?: number, initialReminder?: ReminderRule) {
    setTaskSuccess(null);
    const saved = editing && version
      ? await tasks.update(editing.id, input, version)
      : await tasks.create(input, initialReminder ? [initialReminder] : []);
    savedTaskResult(saved, editing ? "事务已保存" : initialReminder ? "事务及提醒已创建" : "事务已创建");
  }
  function savedTaskResult(saved: PersonalTask, message: string) {
    closeEditor();
    const effects = reminderEffectText(saved.reminder_changes || []);
    setTaskSuccess({ text: effects ? `${message} · ${effects}` : message,
      effects: saved.reminder_changes, impacts: saved.impacts, receipt_id: saved.receipt_id });
  }
  function changeTaskStatus(task: PersonalTask, status: PersonalTaskStatus) {
    setActionError("");
    setTaskSuccess(null);
    const success = status === "completed" ? "事务已完成" : status === "pending" ? "事务已重新打开" : status === "in_progress" ? "事务已开始" : "事务已取消";
    const target = JSON.stringify([task.id, task.version, status]);
    if (statusOperation.current.target !== target) statusOperation.current = { target, id: crypto.randomUUID() };
    void tasks.changeStatus(task, status, statusOperation.current.id).then((saved) => {
      statusOperation.current.target = "";
      savedTaskResult(saved, success);
    }).catch((error) => {
      if (error instanceof ApiError && error.status < 500) statusOperation.current.target = "";
      const review = webReviewFromError(error);
      if (review) setStatusReview(review);
      else setActionError(error instanceof Error ? error.message : "状态更新失败");
    });
  }
  return <section className="personal-tasks"><header><button className="menu-button" onClick={onOpenNavigation}>☰</button><h1>事务</h1><span>应用时区：{tasks.timezone}</span><button onClick={() => void tasks.reload(true)}>刷新</button><button disabled={!tasks.timezone || opening} onClick={() => newTask()}>新建</button></header>
    <nav aria-label="事务视图">
      {(["week", "day", "list"] as const).map((mode) => <button key={mode} type="button" aria-pressed={view === mode} onClick={() => setView(mode)}>{{ week: "周视图", day: "日视图", list: "列表" }[mode]}</button>)}
      <button type="button" onClick={() => setPreferences(true)}>可排窗口</button>
    </nav>
    {view === "list" && <>
    <nav aria-label="事务筛选">{(["active", "all", "completed", "cancelled"] as PersonalTaskFilter[]).map((value) => <button key={value} aria-pressed={tasks.filter === value} onClick={() => tasks.setFilter(value)}>{({ active: "未完成", all: "全部", completed: "已完成", cancelled: "已取消" })[value]}</button>)}</nav>
    <nav aria-label="计划筛选">{(["all", "unscheduled", "scheduled", "ended"] as const).map((value) => <button key={value} aria-pressed={tasks.planFilter === value} onClick={() => tasks.setPlanFilter(value)}>{({ all: "全部计划", unscheduled: "待安排", scheduled: "已安排", ended: "已结束" })[value]}</button>)}</nav>
    <form className="task-query-filters" onSubmit={(event) => { event.preventDefault(); tasks.setKeyword(keywordDraft); }}>
      <label>关键词<input aria-label="事务关键词" value={keywordDraft} onChange={(event) => setKeywordDraft(event.target.value)} /></label>
      <button type="submit">搜索</button>
      <label>截止日期从<input aria-label="截止日期从" type="date" value={tasks.deadlineFrom || ""} onChange={(event) => tasks.setDeadlineFrom(event.target.value || null)} /></label>
      <label>截止日期至（不含）<input aria-label="截止日期至" type="date" value={tasks.deadlineUntil || ""} onChange={(event) => tasks.setDeadlineUntil(event.target.value || null)} /></label>
      <label><input aria-label="仅逾期" type="checkbox" checked={tasks.overdueOnly} onChange={(event) => tasks.setOverdueOnly(event.target.checked)} />仅逾期</label>
    </form></>}
    {tasks.error && <p role="alert">{tasks.error} <button disabled={tasks.pending} onClick={() => void tasks.reload(true)}>重试</button></p>}
    {!deleting && editing === undefined && actionError && <p role="alert">{actionError}</p>}
    {taskSuccess && <><p role="status" className="reminder-success">{taskSuccess.text}</p>
      {taskSuccess.impacts?.map((impact, index) => <p key={index} className="reminder-note">{impact}</p>)}
      {taskSuccess.effects?.map((effect, index) => <p key={index} className="reminder-note">{reminderReasonLabel(effect.reason)} {effect.next_fire_at && "下次提醒 · " + showTime(effect.next_fire_at, tasks.timezone)}</p>)}</>}
    {schedulerStatusError && <p role="status">无法确认后台调度器状态：{schedulerStatusError}</p>}
    {(focusResult || focusLoading || focusError) && <section className="task-focus-results" aria-label={(focusResult?.kind || (focusTarget?.notificationId ? "summary" : "task")) === "summary" ? "摘要关联事务" : "定位事务"}>
      <header><h2>{(focusResult?.kind || (focusTarget?.notificationId ? "summary" : "task")) === "summary" ? "摘要关联事务" : "定位事务"}</h2><button onClick={() => { setFocusResult(null); setFocusError(""); setFocusTarget(null); setFocusLoading(false); }}>清除定位</button></header>
      {focusLoading && <p>正在读取关联事务…</p>}
      {focusError && <p role="alert">{focusError} <button onClick={() => setFocusRetry((value) => value + 1)}>重试</button></p>}
      {focusResult?.items.map((task) => <p key={task.id}><strong>{task.title}</strong> · {labels[task.status]}{task.is_overdue ? " · 逾期" : ""} <button type="button" disabled={!tasks.timezone} onClick={() => void openTask(task.id)}>查看事务详情</button></p>)}
      {focusResult?.missingIds.map((id) => <p key={id} role="status">关联事务已删除</p>)}
      {!focusLoading && !focusError && focusResult && !focusResult.items.length && !focusResult.missingIds.length && <p>没有可显示的关联事务</p>}
    </section>}
    {opening && <p role="status">正在读取日程详情…</p>}
    {tasks.timezone && (view !== "list" || taskSuccess?.receipt_id) && <CalendarHistory revision={tasks.revision} timezone={tasks.timezone}
      receiptId={taskSuccess?.receipt_id} onOpen={openTask} onResolved={resolved} />}
    {view !== "list" ? tasks.timezone && <Suspense fallback={<p role="status">正在加载日历…</p>}>
      <CalendarView key={tasks.timezone} view={view} timezone={tasks.timezone} revision={tasks.revision} date={date} onDate={setDate} onOpen={openTask} onSelect={newTask} />
    </Suspense> : <>
    {tasks.loading && !visibleTasks.length ? <p>正在读取事务…</p> : !visibleTasks.length ? <p>暂无事务</p> : <ul className="task-list">{visibleTasks.map((task) => {
      const summary = task.reminder_summary;
      const primaryStatus = task.status === "pending" || task.status === "in_progress" ? "completed" : "pending";
      const planningTime = task.planning?.kind === "event" ? task.planning.event_time : task.planning?.scheduled_time;
      const planState = task.status === "completed" || task.status === "cancelled" ? "已结束" : !planningTime ? "待安排" : !task.planning.end_time ? planningTime.kind === "date" ? "时间待定" : "结束未知" : planningTime.kind === "date" ? "全天" : "已安排";
      return <li className="task-row" tabIndex={-1} id={`task-${task.id}`} key={task.id}>
        <div className="task-row-heading"><strong>{task.title}</strong><span>{task.planning?.kind === "event" ? "事件" : "任务"}</span><span className={`task-status task-status--${task.status}`}>{labels[task.status]}</span><span>{planState}</span>{planningTime && <span>{task.planning?.kind === "event" ? "发生：" : "计划："}{planningTime.kind === "date" ? planningTime.value : new Date(planningTime.value).toLocaleString("zh-CN", { timeZone: tasks.timezone })}</span>}{task.deadline && <span>截止：{task.deadline.kind === "date" ? task.deadline.value : new Date(task.deadline.value).toLocaleString("zh-CN", { timeZone: tasks.timezone })}</span>}{task.is_overdue && <b>逾期</b>}</div>
        {task.planning?.end_time && <p>结束 · {showTime(task.planning.end_time.value, tasks.timezone)}{task.planning.end_time.kind === "date" && "（不含）"}{task.planning.estimated && " · 估时"}</p>}
        {task.planning?.busy === false && <p>不占用时间</p>}
        {task.planning?.time_text && <p>时间原文：{task.planning.time_text}</p>}
        {task.planning?.related_task_id && <p><button type="button" onClick={() => setFocusTarget({ taskId: task.planning!.related_task_id! })}>查看关联事件</button></p>}
        {task.description && <p>{task.description}</p>}
        <div className="task-reminder-summary" aria-live="polite">
          {summary.active_count > 0 && summary.next_fire_at ? <span>下次提醒：{new Date(summary.next_fire_at).toLocaleString("zh-CN", { timeZone: tasks.timezone })} · {tasks.timezone}{summary.active_count > 1 ? `（另有 ${summary.active_count - 1} 条）` : ""}</span> : <span>无待触发提醒</span>}
        </div>
        <FollowupDetails taskKind={task.planning?.kind} taskId={task.id} taskVersion={task.version} taskStatus={task.status} timezone={tasks.timezone} schedulerEnabled={schedulerEnabled} onChanged={(result) => {
          if (result.receipt_id || result.impacts?.length || result.changes?.length) {
            setTaskSuccess({ text: "跟进与日程变更已保存", effects: result.changes, impacts: result.impacts, receipt_id: result.receipt_id });
          }
          void tasks.reload(true);
        }} />
        {onNavigateWork && <TaskAttentions taskId={task.id} onWork={onNavigateWork} />}
        {onOpenBackground && <BackgroundTaskLinks taskId={task.id} onOpen={onOpenBackground} />}
        <div className="task-row-actions">
          <button className="task-primary-action" disabled={tasks.pending} onClick={() => changeTaskStatus(task, primaryStatus)}>{primaryStatus === "completed" ? "完成" : "重新打开"}</button>
          <button onClick={() => setReminding(task)}>{task.status === "pending" || task.status === "in_progress" ? "提醒" : "查看提醒"}</button>
          <details className="task-more"><summary>更多</summary><div>
            <button disabled={tasks.pending} onClick={() => setEditing(task)}>编辑事务</button>
            {(next[task.status] || []).filter((status) => status !== primaryStatus).map((status) => <button key={status} disabled={tasks.pending} onClick={() => changeTaskStatus(task, status)}>{labels[status]}</button>)}
            <button disabled={tasks.pending} onClick={() => { setActionError(""); setDeleting(task); }}>删除</button>
          </div></details>
        </div>
      </li>;
    })}</ul>}
    {!tasks.loading && tasks.hasMore && <button disabled={tasks.loadingMore || tasks.pending} onClick={() => void tasks.loadMore()}>{tasks.loadingMore ? "正在加载…" : "加载更多"}</button>}
    </>}
    {preferences && <CalendarPreferencesDialog onClose={() => setPreferences(false)} onSaved={() => { setPreferences(false); setTaskSuccess({ text: "可排窗口已保存" }); void tasks.reload(true); }} />}
    {statusReview && <Dialog title="重新打开事务" onClose={() => { if (!resolving) setStatusReview(null); }}>
      <CalendarReviewCard review={statusReview} timezone={tasks.timezone} origin="web" onResolved={resolved} onBusy={setResolving} />
    </Dialog>}
    {editing !== undefined && <Dialog title={editing ? "编辑事务" : "新建事务"} onClose={() => { if (!tasks.pending && !resolving) { closeEditor(); void tasks.reload(true); } }}>
      {actionError && <p role="alert">{actionError}</p>}
      <PersonalTaskEditor task={editing} timezone={tasks.timezone} interval={interval} pending={tasks.pending || resolving} onSave={save} onReload={getPersonalTask}
        onBusy={setResolving} onResolved={resolved} onClose={(hasReview) => { closeEditor(); if (hasReview) void tasks.reload(true); }} onRemind={setReminding}
        onCancel={(task) => changeTaskStatus(task, "cancelled")} />
    </Dialog>}
    {deleting && <Dialog title="删除事务" onClose={() => { if (!tasks.pending) { setActionError(""); setDeleting(null); } }}><p>永久删除“{deleting.title}”及其提醒和关联通知，无法恢复。</p>{actionError && <p role="alert">{actionError}</p>}<footer><button disabled={tasks.pending} onClick={() => { setActionError(""); setDeleting(null); }}>取消</button><button disabled={tasks.pending} onClick={() => { setActionError(""); void tasks.remove(deleting).then(() => setDeleting(null)).catch((error) => setActionError(error instanceof Error ? error.message : "删除失败")); }}>确认删除</button></footer></Dialog>}
    {reminding && <TaskReminders task={reminding} onClose={() => setReminding(null)} onChanged={() => void tasks.reload(true)} />}
  </section>;
}
