import { useRef, useState, type FormEvent } from "react";
import { ApiError, checkCalendarTask } from "./api";
import { CalendarReviewCard, CalendarReviewContent, webReviewFromError } from "./CalendarReviewCard";
import { CalendarTimeFields } from "./CalendarTimeFields";
import { addMicros, draftTime, elapsedMicros, plannedStart, shiftEnd, showTime, timeDraft, validOrder } from "./calendarTime";
import { desktopConnected } from "./desktop/transport";
import { RelatedEventField } from "./RelatedEventField";
import { addDaysToDateInput, dateTimeInputValue } from "./reminderTime";
import type { AssistantOperationResult, CalendarCheck, CalendarDecision, CalendarSelection, CalendarReview, PersonalTask, PersonalTaskInput, ReminderRule, TaskDeadline } from "./types";

type InitialReminderKind = "none" | "at" | "before_deadline" | "before_date" | "before_start";
type Precision = "none" | TaskDeadline["kind"];
type EndMode = "keep" | "explicit" | "duration" | "none" | "choose";

function endpoint(value: string): TaskDeadline {
  return { kind: value.includes("T") ? "datetime" : "date", value };
}

export function PersonalTaskEditor({ task, timezone, pending, onSave, onReload, onClose, interval, onResolved, onBusy, onCancel, onRemind }: {
  task: PersonalTask | null; timezone: string; pending: boolean; interval?: CalendarSelection;
  onSave: (input: PersonalTaskInput, version?: number, reminder?: ReminderRule) => Promise<void>;
  onReload: (id: string) => Promise<PersonalTask>; onClose: (hasReview: boolean) => void;
  onResolved: (result: AssistantOperationResult, decision: CalendarDecision) => void;
  onBusy: (value: boolean) => void; onCancel?: (current: PersonalTask) => void; onRemind?: (current: PersonalTask) => void;
}) {
  const [base, setBase] = useState(task);
  const baseStart = base ? plannedStart(base.planning) : interval ? endpoint(interval.start) : null;
  const baseEnd = base ? base.planning.end_time : interval ? endpoint(interval.end) : null;
  const [title, setTitle] = useState(task?.title || "");
  const [description, setDescription] = useState(task?.description || "");
  const [planKind, setPlanKind] = useState(task?.planning.kind || "task");
  const [precision, setPrecision] = useState<Precision>(baseStart?.kind || "none");
  const [start, setStart] = useState(() => timeDraft(baseStart, timezone, interval?.verifyWallTime));
  const [end, setEnd] = useState(() => timeDraft(baseEnd, timezone, interval?.verifyWallTime));
  const [endMode, setEndMode] = useState<EndMode>(interval?.verifyWallTime ? "explicit" : baseEnd ? "keep" : "none");
  const [duration, setDuration] = useState("");
  const [busy, setBusy] = useState(task?.planning.busy ?? true);
  const [estimated, setEstimated] = useState(task?.planning.estimated ?? false);
  const [reported, setReported] = useState(false);
  const [timeText, setTimeText] = useState(task?.planning.time_text || "");
  const [relatedTaskId, setRelatedTaskId] = useState(task?.planning.related_task_id || null);
  const [kind, setKind] = useState<Precision>(task?.deadline?.kind || "none");
  const [deadline, setDeadline] = useState(() => timeDraft(task?.deadline, timezone));
  const today = dateTimeInputValue(new Date().toISOString(), timezone);
  const [initialReminderKind, setInitialReminderKind] = useState<InitialReminderKind>("none");
  const [reminder, setReminder] = useState({ date: today.date, time: "15:00", instant: "" });
  const [offset, setOffset] = useState("30");
  const [localTime, setLocalTime] = useState("09:00");
  const [error, setError] = useState("");
  const [conflict, setConflict] = useState(false);
  const [candidate, setCandidate] = useState<PersonalTask | null>(null);
  const [check, setCheck] = useState<CalendarCheck | null>(null);
  const [review, setReview] = useState<CalendarReview | null>(null);
  const [revising, setRevising] = useState(false);
  const operation = useRef<{ signature: string; id: string } | null>(null);
  const hasDeadline = kind !== "none" && deadline.date && (kind === "date" || deadline.time);

  function selectPrecision(next: Precision) {
    setPrecision(next);
    if (next === "none") {
      setStart(timeDraft(null, timezone)); setEnd(timeDraft(null, timezone)); setEndMode("none"); setEstimated(false); setReported(false);
    } else if (endMode !== "none") setEndMode("choose");
    if (next !== "datetime" && initialReminderKind === "before_start") setInitialReminderKind("none");
  }

  function selectDeadlineKind(nextKind: Precision) {
    setKind(nextKind);
    if ((initialReminderKind === "before_deadline" && nextKind !== "datetime") || (initialReminderKind === "before_date" && nextKind !== "date")) setInitialReminderKind("none");
  }

  function readDraft() {
    const selected: TaskDeadline | null = precision === "none" ? null : { kind: precision, value: precision === "date" ? start.date : draftTime(start, timezone) };
    let finish: TaskDeadline | null = null;
    if (selected) {
      if (endMode === "choose") throw new Error("请重新指定结束时间，或明确选择结束未知。");
      if (endMode === "keep" && baseStart && baseEnd) finish = selected.value === baseStart.value ? baseEnd : shiftEnd(baseStart, baseEnd, selected);
      if (endMode === "explicit") finish = { kind: selected.kind, value: selected.kind === "date" ? end.date : draftTime(end, timezone) };
      if (endMode === "duration") {
        if (!Number.isInteger(Number(duration)) || Number(duration) <= 0) throw new Error("请填写正整数分钟数");
        finish = addMicros(selected.value, BigInt(duration) * 60_000_000n);
      }
      if (finish && !validOrder(selected, finish)) throw new Error("结束时间必须晚于开始时间");
    }
    const planning = {
      kind: planKind, event_time: planKind === "event" ? selected : null, scheduled_time: planKind === "task" ? selected : null,
      end_time: finish, busy, estimated: planKind === "task" && endMode === "keep" && estimated,
      time_text: timeText, related_task_id: relatedTaskId,
    };
    const due: TaskDeadline | null = kind === "none" ? null : { kind, value: kind === "date" ? deadline.date : draftTime(deadline, timezone) };
    let rule: ReminderRule | undefined;
    if (initialReminderKind === "at") rule = { kind: "at", at: draftTime(reminder, timezone) };
    if (initialReminderKind === "before_deadline") rule = { kind: "before_deadline", offset_minutes: 1440 };
    if (initialReminderKind === "before_date") rule = { kind: "before_date", days_before: 1, local_time: localTime };
    if (initialReminderKind === "before_start") rule = { kind: planKind === "event" ? "before_event" : "before_scheduled", offset_minutes: Number(offset) };
    const input = {
      title: title.trim(), description, deadline: due, planning,
      ...(selected?.kind === "datetime" && interval?.constraints ? { constraints: interval.constraints } : {}),
      ...(reported && planKind === "event" ? { change_origin: "reported" as const } : {}),
      ...(review ? { review_id: review.request_id, review_version: review.version } : {}),
    };
    return { input, rule };
  }

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (pending || (review && !revising)) return;
    setError("");
    try {
      const { input, rule } = readDraft();
      const preview = (event.nativeEvent as SubmitEvent).submitter?.getAttribute("value") === "preview";
      if (reported && base && (input.title !== base.title || input.description !== base.description ||
          input.deadline?.value !== base.deadline?.value)) {
        throw new Error("登记对方改期只保存安排，请将标题、说明或截止变更分开保存。");
      }
      if (preview || (!check && base?.planning.kind === "event" && planKind === "event" &&
          input.planning.event_time && input.planning.event_time.value !== baseStart?.value)) {
        onBusy(true);
        try {
          const result = await checkCalendarTask(input, base);
          setCheck(result);
          if (preview || result.impacts.length || result.violations.length) return;
        } finally { onBusy(false); }
      }
      const signature = JSON.stringify([input, base?.version, rule]);
      if (operation.current?.signature !== signature) operation.current = { signature, id: crypto.randomUUID() };
      await onSave({ ...input, operation_id: operation.current.id }, base?.version, rule);
    } catch (reason) {
      const next = webReviewFromError(reason);
      if (next) { setReview(next); setRevising(false); return; }
      setError(reason instanceof Error ? reason.message : "保存失败");
      setConflict(reason instanceof ApiError && ["personal_task_version_conflict", "version_conflict"].includes(reason.code));
    }
  }

  async function loadCurrent() {
    if (!task) return;
    try { setCandidate(await onReload(task.id)); setError(""); }
    catch (reason) { setError(reason instanceof Error ? reason.message : "重新读取失败"); }
  }

  function acceptCurrent() {
    if (!candidate) return;
    setBase(candidate); setTitle(candidate.title); setDescription(candidate.description);
    const plan = candidate.planning, nextStart = plannedStart(plan);
    setPlanKind(plan.kind); setPrecision(nextStart?.kind || "none");
    setStart(timeDraft(nextStart, timezone)); setEnd(timeDraft(plan.end_time, timezone)); setEndMode(plan.end_time ? "keep" : "none");
    setBusy(plan.busy ?? true); setEstimated(plan.estimated ?? false); setReported(false);
    setTimeText(plan.time_text); setRelatedTaskId(plan.related_task_id);
    setKind(candidate.deadline?.kind || "none"); setDeadline(timeDraft(candidate.deadline, timezone));
    setCandidate(null); setConflict(false); setError(""); setCheck(null);
  }

  if (review && !revising) return <CalendarReviewCard review={review} timezone={timezone} origin="web" onResolved={onResolved} onBusy={onBusy}
    onEdit={(current, slot) => {
      setReview(current); setRevising(true); setCheck(null);
      if (slot) {
        const next = endpoint(slot.start);
        const keepEstimate = estimated && endMode === "keep" && baseStart && baseEnd &&
          elapsedMicros(slot) === elapsedMicros({ start: baseStart.value, end: baseEnd.value });
        selectPrecision(next.kind); setStart(timeDraft(next, timezone)); setEnd(timeDraft(endpoint(slot.end), timezone));
        setEndMode(keepEstimate ? "keep" : "explicit");
      }
    }} />;

  const isEvent = planKind === "event";
  const isDate = precision === "date";
  const oldPrecision = baseStart?.kind;
  const changedStart = baseStart && (precision !== oldPrecision || (base && planKind !== base.planning.kind) || (isDate ? start.date : start.instant) !== baseStart.value);
  return <form className="task-editor reminder-form" onChange={() => setCheck(null)} onSubmit={(event) => void submit(event)}>
    <p className="reminder-note">应用时区 · {timezone}</p>
    {review && <p>正在改选「{review.summary}」 · v{review.version} <button type="button" disabled={pending} onClick={() => setRevising(false)}>返回确认</button></p>}
    <label>标题<input data-initial-focus={desktopConnected() ? "" : undefined} required disabled={pending} value={title} onChange={(event) => setTitle(event.target.value)} /></label>
    <label>说明<textarea disabled={pending} value={description} onChange={(event) => setDescription(event.target.value)} /></label>
    <label className="task-plan-option">事务种类<select disabled={pending} value={planKind} onChange={(event) => { setPlanKind(event.target.value as typeof planKind); setReported(false); }}><option value="task">任务</option><option value="event">事件</option></select></label>
    <label className="task-plan-option">安排类型<select disabled={pending} value={precision} onChange={(event) => selectPrecision(event.target.value as Precision)}><option value="none">未安排</option><option value="date">日期</option><option value="datetime">具体时刻</option></select></label>
    {precision !== "none" && <>
      <CalendarTimeFields label={isEvent ? "事件发生时间" : "计划执行时间"} dateLabel={isEvent ? "事件日期" : "计划日期"} timeLabel={isEvent ? "事件时刻" : "计划时刻"} timezone={timezone} value={start} onChange={setStart} dateOnly={isDate} disabled={pending} />
      <label>结束方式<select required disabled={pending} value={endMode} onChange={(event) => {
        const next = event.target.value as EndMode;
        setEndMode(next);
        if (next === "explicit" && start.date && !end.date) setEnd({ date: isDate ? addDaysToDateInput(start.date, 1) : start.date, time: "", instant: "" });
      }}>
        {endMode === "choose" && <option value="choose" disabled>请选择结束方式</option>}
        {!interval?.verifyWallTime && baseEnd && baseEnd.kind === precision && <option value="keep">保持原时长</option>}
        <option value="none">{isDate ? "时间待定，不占全天" : "结束未知"}</option>
        <option value="explicit">{isDate ? "全天，指定结束日期" : "指定结束时刻"}</option>
        {!isDate && <option value="duration">指定时长</option>}
      </select></label>
      {endMode === "keep" && baseEnd && <p className="reminder-note">原结束 · {showTime(baseEnd.value, timezone)}{isDate && "（不含）"}{changedStart && "，将按原时长平移"}</p>}
      {endMode === "explicit" && <CalendarTimeFields label={isDate ? "全天结束日期（不含）" : "结束时间"} dateLabel="结束日期" timeLabel="结束时刻" timezone={timezone} value={end} onChange={setEnd} dateOnly={isDate} disabled={pending} />}
      {endMode === "duration" && <label>时长（分钟）<input required disabled={pending} min="1" step="1" type="number" value={duration} onChange={(event) => setDuration(event.target.value)} /></label>}
      {!isEvent && estimated && endMode === "keep" && <p>时长为助理估计。<button type="button" disabled={pending} onClick={() => setEstimated(false)}>确认实际时长</button></p>}
      {isEvent && base?.planning.kind === "event" && <label className="calendar-check"><input type="checkbox" disabled={pending} checked={reported} onChange={(event) => setReported(event.target.checked)} />对方已改期，登记实际变更</label>}
    </>}
    {precision === "datetime" && interval?.constraints && <p className="reminder-note">沿用查询范围 {showTime(interval.constraints.from, timezone)} 至 {showTime(interval.constraints.until, timezone)}
      {interval.constraints.duration_minutes ? `，连续 ${interval.constraints.duration_minutes} 分钟` : ""}。如需扩大范围，请重新查空闲。</p>}
    {interval?.verifyWallTime && <p className="reminder-note">拖选区间遇到夏令时切换，请核对起止时刻与偏移。</p>}
    <label className="calendar-check"><input type="checkbox" disabled={pending} checked={busy} onChange={(event) => setBusy(event.target.checked)} />占用时间</label>
    <label>时间原文<input disabled={pending} value={timeText} onChange={(event) => setTimeText(event.target.value)} /></label>
    <RelatedEventField taskId={task?.id} id={relatedTaskId} onChange={setRelatedTaskId} disabled={pending} />
    <label>截止类型<select disabled={pending} value={kind} onChange={(event) => selectDeadlineKind(event.target.value as Precision)}><option value="none">无截止</option><option value="date">日期</option><option value="datetime">具体时刻</option></select></label>
    {kind !== "none" && <CalendarTimeFields label={kind === "date" ? "截止日期" : "截止日期和时刻"} dateLabel="截止日期" timeLabel="截止时刻" timezone={timezone} value={deadline} onChange={setDeadline} dateOnly={kind === "date"} disabled={pending} />}
    {base?.deadline && kind !== base.deadline.kind && <p className="reminder-note">保存后，依赖原截止类型的活动提醒会取消。</p>}
    {base && changedStart && <p className="reminder-note">{precision !== "datetime" || planKind !== base.planning.kind ? "不再匹配的开始前提醒会取消。" : "相对提醒将随开始时间调整，若提醒时刻已过将暂停。"}相关跟进会重算，关联任务不会自动改期。</p>}
    {base && !changedStart && endMode !== (baseEnd ? "keep" : "none") && <p className="reminder-note">仅修改结束时间将重算相关跟进，开始前提醒不变。</p>}
    {!task && <fieldset className="initial-reminder">
      <legend>初始提醒</legend>
      <label>添加提醒<select disabled={pending} value={initialReminderKind} onChange={(event) => setInitialReminderKind(event.target.value as InitialReminderKind)}>
        <option value="none">暂不添加</option><option value="at">指定日期和时刻</option>
        <option value="before_start" disabled={precision !== "datetime"}>{isEvent ? "事件前" : "执行前"}</option>
        <option value="before_deadline" disabled={kind !== "datetime" || !hasDeadline}>具体时刻截止前一天</option>
        <option value="before_date" disabled={kind !== "date" || !hasDeadline}>日期截止前一天</option>
      </select></label>
      {initialReminderKind === "at" && <CalendarTimeFields label="提醒日期和时刻" dateLabel="提醒日期" timeLabel="提醒时刻" timezone={timezone} value={reminder} onChange={setReminder} disabled={pending} />}
      {initialReminderKind === "before_start" && <label>提前分钟数<input type="number" min="0" step="1" required disabled={pending} value={offset} onChange={(event) => setOffset(event.target.value)} /></label>}
      {initialReminderKind === "before_date" && <label>截止前提醒时刻 · {timezone}<input aria-label="截止前提醒时刻" disabled={pending} required type="time" value={localTime} onChange={(event) => setLocalTime(event.target.value)} /></label>}
      <div className="reminder-quick-actions">
        <button type="button" disabled={pending || today.time >= "15:00"} onClick={() => { setInitialReminderKind("at"); setReminder({ date: today.date, time: "15:00", instant: "" }); }}>今天 15:00</button>
        <button type="button" disabled={pending} onClick={() => { setInitialReminderKind("at"); setReminder({ date: addDaysToDateInput(today.date, 1), time: "09:00", instant: "" }); }}>明天 09:00</button>
        <button type="button" disabled={pending || !hasDeadline} onClick={() => { setInitialReminderKind(kind === "date" ? "before_date" : "before_deadline"); setLocalTime("09:00"); }}>截止前 1 天</button>
      </div>
    </fieldset>}
    {check && <section aria-label="日程影响预览" className="calendar-card">
      <CalendarReviewContent review={check} timezone={timezone} />
      <p>保存时会重新检查。冲突或时间风险需要另行确认。</p>
    </section>}
    {error && <p role="alert" className="reminder-error">{error}</p>}
    {conflict && <div className="reminder-conflict"><button type="button" disabled={pending} onClick={() => void loadCurrent()}>重新读取</button>{candidate && <><p>重新读取的版本为 {candidate.version}。确认后会替换当前草稿。</p><button type="button" disabled={pending} onClick={acceptCurrent}>确认替换草稿</button></>}</div>}
    <footer>
      {onRemind && base && <button type="button" disabled={pending} onClick={() => onRemind(base)}>管理提醒</button>}
      {onCancel && base && ["pending", "in_progress"].includes(base.status) && !review &&
        <button type="button" disabled={pending} onClick={() => onCancel(base)}>取消此安排并结束事务</button>}
      <button type="button" disabled={pending} onClick={() => onClose(!!review)}>关闭</button>
      <button className="reminder-primary" type="submit" disabled={pending || !title.trim()}>保存事务</button>
      {precision !== "none" && <button type="submit" value="preview" disabled={pending || !title.trim()}>检查影响</button>}
    </footer>
  </form>;
}
