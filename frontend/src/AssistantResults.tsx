import { useEffect, useState } from "react";
import { getCalendarReceipt } from "./api";
import { CalendarChanges, CalendarReviewContent } from "./CalendarReviewCard";
import { CalendarNotes, Coverage, SlotResults } from "./CalendarSummary";
import { plannedStart, showInterval, showTime } from "./calendarTime";
import { reminderReasonLabel } from "./reminderPresentation";
import type { CalendarCheck, CalendarPreferences, CalendarReceipt, CalendarRange, CalendarSlots, PersonalTaskPlanning, AssistantOperation, AssistantRunResults, AssistantTaskRef } from "./types";

const taskStatus: Record<AssistantTaskRef["status"], string> = {
  pending: "待办", in_progress: "进行中", completed: "已完成", cancelled: "已取消",
};
const outcomeLabels: Record<AssistantOperation["result"]["outcome"], string> = {
  succeeded: "已成功", failed: "失败", partial: "部分成功",
};

/** 服务端快照按原顺序展示；定位始终使用真实事务ID。 */
export function AssistantResults({
  results,
  errors,
  loading,
  onOpenTask,
  onRetry,
}: {
  results: AssistantRunResults[];
  errors: Array<{ runId: string; message: string }>;
  loading: boolean;
  onOpenTask: (taskId: string) => void;
  onRetry: (runId: string) => void;
}) {
  const writes = results.flatMap((result) => result.operations
    .filter((operation) => operation.origin !== "web" && operation.run_id === result.run_id)
    .filter((operation) => operation.result.operation.startsWith("calendar.") || operation.result.calendar_review || ["followups.feedback", "tasks.create", "tasks.update", "tasks.status", "reminders.create", "reminders.update", "reminders.status", "batch.apply", "plans.apply"].includes(operation.result.operation))
    .map((operation) => ({ runId: result.run_id, operation })));
  return <section className="assistant-results" aria-label="助理执行结果">
    {loading && <p role="status">正在同步…</p>}
    {errors.map((error) => <p className="assistant-result-error" role="alert" key={error.runId}>
      {error.message}<button type="button" onClick={() => onRetry(error.runId)}>重试读取结果</button>
    </p>)}
    {results.flatMap((result) => result.result_sets.map((set) => <article className="assistant-result-card" key={set.id}>
      <header><strong>查询快照</strong><small>运行 {result.run_id}</small></header>
      {!set.items.length ? <p className="muted">这次查询没有匹配事务。</p> : <ol>
        {set.items.map((item) => <li key={item.id}>
          <button type="button" onClick={() => onOpenTask(item.id)}>{item.title}</button>
          <span>{taskStatus[item.status]} · v{item.version}</span>
          <small>{item.description}</small>
          {item.deadline && <small>截止：{item.deadline}</small>}
          <PlanningSummary plan={item.planning} />
          {item.planning.time_text && <small>时间原文：{item.planning.time_text}</small>}
          {item.reminder_summary && <small>{item.reminder_summary}</small>}
        </li>)}
      </ol>}
    </article>))}
    {writes.map(({ runId, operation }) => <OperationResult key={`${runId}:${operation.operation_key}`} runId={runId} operation={operation} onOpenTask={onOpenTask} />)}
    {!loading && !results.length && !errors.length && <p className="muted">完成事务查询或操作后，结果会显示在这里。</p>}
  </section>;
}

function PlanningSummary({ plan }: { plan: PersonalTaskPlanning }) {
  const start = plannedStart(plan);
  if (!start) return null;
  return <small>{plan.kind === "event" ? "发生：" : "计划："}
    {plan.end_time ? showInterval({ start: start.value, end: plan.end_time.value }) : showTime(start.value) + (start.kind === "date" ? " 时间待定" : " 结束未知")}
    {plan.estimated && " · 估时"}{plan.busy === false && " · 不占用"}
  </small>;
}

function ReceiptDetail({ id, onOpen }: { id: string; onOpen: (taskId: string) => void }) {
  const [receipt, setReceipt] = useState<CalendarReceipt | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    setReceipt(null); setError("");
    void getCalendarReceipt(id, "tool").then((value) => {
      if (value.receipt_id !== id) throw new Error("日程回执不匹配");
      if (active) setReceipt(value);
    }).catch((reason) => { if (active) setError(reason instanceof Error ? reason.message : "无法读取日程回执"); });
    return () => { active = false; };
  }, [id]);
  if (error) return <p role="alert">{error}</p>;
  return receipt && <><p>日程回执 · {receipt.summary}</p><small>操作时的快照 · {receipt.receipt_id}</small><CalendarChanges changes={receipt.changes} timezone={receipt.timezone} onOpen={onOpen} />
    {receipt.impacts?.map((impact, i) => <p key={i}>联动 · {impact}</p>)}
    {receipt.can_undo && <small>如需撤销，请在助理对话中说明。</small>}</>;
}

function OperationResult({ runId, operation, onOpenTask }: { runId: string; operation: AssistantOperation; onOpenTask: (taskId: string) => void }) {
  const { calendar_review: review, receipt_id, data } = operation.result;
  const snapshot = data as CalendarSlots | CalendarRange | CalendarCheck | CalendarPreferences | { kind: "calendar_receipts"; items: CalendarReceipt[] } | null;
  const isBatch = operation.result.operation === "batch.apply";
  const tasks = isBatch ? [] : operation.result.task_refs;
  const reminderTaskIds = isBatch ? [] : [...new Set(operation.result.reminder_refs.map((reminder) => reminder.task_id))];
  const taskIds = new Set(tasks.map((task) => task.id));
  const header = operation.result.outcome === "succeeded" ? "操作结果" : operation.result.outcome === "failed" ? "操作失败" : "操作部分完成";
  return <article className="assistant-result-card">
    <header><strong>{review ? "提案记录" : header}</strong><small>{outcomeLabels[operation.result.outcome]} · 运行 {runId}</small></header>
    {operation.result.error && <p className="assistant-operation-error" role="alert">{operation.result.error.message}</p>}
    {review?.origin === "tool" && (!review.run_id || review.run_id === runId) && <><small>当时的提案快照，当前状态请查看对话。</small><CalendarReviewContent review={review} /></>}
    {operation.result.impacts?.map((impact, index) => <p key={index}>联动 · {impact}</p>)}
    {snapshot?.kind === "calendar_receipts" && snapshot.items.map((item) => <ReceiptDetail key={item.receipt_id} id={item.receipt_id} onOpen={onOpenTask} />)}
    {snapshot?.kind === "calendar_check" && <CalendarReviewContent review={snapshot} />}
    {snapshot?.kind === "calendar_preferences" && <>
      <p>可排窗口 · {snapshot.timezone} · v{snapshot.version}</p>
      {!snapshot.windows.length && <p>使用默认窗口</p>}
      {snapshot.windows.map((row, i) => <p key={i}>周{"一二三四五六日"[row.weekday - 1]} · {row.start}–{row.end} · {{ allow: "允许", block: "禁止", prefer: "优先", avoid: "尽量避开" }[row.mode]}</p>)}
    </>}
    {receipt_id && operation.result.outcome === "succeeded" && <ReceiptDetail id={receipt_id} onOpen={onOpenTask} />}
    {snapshot?.kind === "calendar_range" && <>
      <Coverage sources={snapshot.coverage} timezone={snapshot.timezone} />
      <CalendarNotes title="日程" items={snapshot.items} timezone={snapshot.timezone} onOpen={onOpenTask} />
      <CalendarNotes title="截止" items={snapshot.deadlines} timezone={snapshot.timezone} onOpen={onOpenTask} />
      <CalendarNotes title="时间待核对" items={snapshot.uncertain} timezone={snapshot.timezone} onOpen={onOpenTask} />
    </>}
    {snapshot?.kind === "calendar_slots" && <SlotResults slots={snapshot} onOpen={onOpenTask} />}
    {operation.result.changes.map((change) => <p key={change.id}>提醒 · {{ cancelled: "取消", rescheduled: "改期", paused: "暂停" }[change.action]} {reminderReasonLabel(change.reason)} {change.next_fire_at && showTime(change.next_fire_at)}</p>)}
    {isBatch ? <ol className="assistant-batch-result-items">{operation.result.items.map((item) => <li key={item.index}>
      <strong>项目 {item.index}：{outcomeLabels[item.outcome]}</strong>
      {item.error && <p className="assistant-operation-error" role="alert">{item.error.message}</p>}
      {(item.task_refs.length > 0 || item.reminder_refs.length > 0) && <ul>
        {item.task_refs.map((task) => <li key={task.id}><button type="button" onClick={() => onOpenTask(task.id)}>{task.title}</button><span>{taskStatus[task.status]} · v{task.version}</span><PlanningSummary plan={task.planning} /></li>)}
        {[...new Set(item.reminder_refs.map((reminder) => reminder.task_id))].filter((id) => !item.task_refs.some((task) => task.id === id)).map((id) => <li key={id}><button type="button" onClick={() => onOpenTask(id)}>打开提醒所属事务</button></li>)}
      </ul>}
    </li>)}</ol> : (tasks.length > 0 || reminderTaskIds.length > 0) && <ul>
      {tasks.map((task) => <li key={task.id}><button type="button" onClick={() => onOpenTask(task.id)}>{task.title}</button><span>{taskStatus[task.status]} · v{task.version}</span><PlanningSummary plan={task.planning} /></li>)}
      {reminderTaskIds.filter((id) => !taskIds.has(id)).map((id) => <li key={id}><button type="button" onClick={() => onOpenTask(id)}>打开提醒所属事务</button></li>)}
    </ul>}
  </article>;
}
