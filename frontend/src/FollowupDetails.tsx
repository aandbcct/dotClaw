import { useCallback, useEffect, useState, type FormEvent, type MouseEvent } from "react";
import { Dialog } from "./Dialog";
import { ChevronRight } from "lucide-react";
import { ApiError, getTaskFollowup, recordTaskFollowupFeedback, retryTaskFollowup, setTaskFollowup, stopTaskFollowup } from "./api";
import { CalendarReviewCard, webReviewFromError } from "./CalendarReviewCard";
import { CalendarTimeFields } from "./CalendarTimeFields";
import { draftTime, timeDraft } from "./calendarTime";
import { dateTimeToRfc3339 } from "./reminderTime";
import type { PersonalTask, CalendarReview, PersonalTaskKind, AssistantOperationResult, FollowupDetail, FollowupFeedbackRequest, FollowupRetryRequest, FollowupSetRequest, FollowupStopRequest, PersonalTaskStatus } from "./types";

interface PendingAction { requestId: string; label: string; send: () => Promise<AssistantOperationResult>; }

export function FollowupDetails({ taskKind, taskId, desktopTask, taskVersion, taskStatus, timezone, schedulerEnabled, onChanged }: {
  taskId: string;
  taskKind?: PersonalTaskKind;
  desktopTask?: Pick<PersonalTask, "title" | "planning" | "deadline">;
  taskVersion: number;
  taskStatus: PersonalTaskStatus;
  timezone: string;
  schedulerEnabled: boolean | null;
  onChanged: (result: AssistantOperationResult) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const [loading, setLoading] = useState(false);
  const [detail, setDetail] = useState<FollowupDetail | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState("");
  const [conflict, setConflict] = useState(false);
  const [busy, setBusy] = useState(false);
  const [retryAction, setRetryAction] = useState<PendingAction | null>(null);
  const [editingAgreement, setEditingAgreement] = useState(false);
  const [agreement, setAgreement] = useState("");
  const [checkAt, setCheckAt] = useState("");
  const arrangement = detail?.arrangement || null;
  const needsTime = desktopTask && !desktopTask.deadline && !desktopTask.planning?.scheduled_time
    && !desktopTask.planning?.event_time && (!arrangement || arrangement.status === "stopped");
  const [report, setReport] = useState<FollowupFeedbackRequest["report"]>("updated");
  const [summary, setSummary] = useState("");
  const [blocker, setBlocker] = useState("");
  const [contact, setContact] = useState(() => timeDraft(null, timezone));
  const [schedule, setSchedule] = useState(() => timeDraft(null, timezone));
  const [adjustTime, setAdjustTime] = useState(false);
  const [adjustContact, setAdjustContact] = useState(false);
  const [review, setReview] = useState<CalendarReview | null>(null);
  const [revising, setRevising] = useState(false);
  const [nextContactPurpose, setNextContactPurpose] = useState("");
  const [contactAfterDraft, setContactAfterDraft] = useState({ date: "", time: "", instant: "" });
  const [contactAfterChanged, setContactAfterChanged] = useState(false);
  const [clearContactAfter, setClearContactAfter] = useState(false);

  const reload = useCallback(async (resetPending = true, updateDrafts = true) => {
    setLoading(true);
    setError("");
    try {
      const response = await getTaskFollowup(taskId);
      setDetail(response.followup);
      if (updateDrafts) {
        setAgreement(response.followup?.arrangement?.agreement || "");
        setCheckAt("");
        const nextContact = response.followup?.arrangement?.next_contact;
        setContact(timeDraft(nextContact ? { kind: "datetime", value: nextContact.at } : null, timezone));
        setNextContactPurpose(nextContact?.purpose || "");
        const contactAfter = response.followup?.arrangement?.contact_after;
        setContactAfterDraft(contactAfter ? timeDraft({ kind: "datetime", value: contactAfter }, timezone) : { date: "", time: "", instant: "" });
        setContactAfterChanged(false);
        setClearContactAfter(false);
      }
      setLoaded(true);
      setConflict(false);
      if (resetPending) setRetryAction(null);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "读取跟进失败");
    } finally {
      setLoading(false);
    }
  }, [taskId, timezone]);

  useEffect(() => { if (expanded && !loaded) void reload(); }, [expanded, loaded, reload]);
  useEffect(() => {
    if (expanded && loaded && detail && detail.task.version !== taskVersion) void reload(false, false);
  }, [expanded, loaded, detail?.task.version, taskVersion, reload]);

  async function runAction(action: PendingAction): Promise<void> {
    setBusy(true);
    setError("");
    try {
      const result = await action.send();
      if (result.outcome === "failed") {
        const code = result.error?.code || "execution_error";
        setConflict(code === "version_conflict" || code === "key_conflict");
        setError(result.error?.message || "跟进操作失败");
        setRetryAction(null);
        return;
      }
      setRetryAction(null);
      setEditingAgreement(false);
      if (action.label === "记录进展") {
        setSummary(""); setBlocker(""); setReview(null); setRevising(false); setAdjustTime(false); setAdjustContact(false);
      }
      await reload(false, true);
      onChanged(result);
    } catch (reason) {
      const nextReview = webReviewFromError(reason);
      if (nextReview) {
        setReview(nextReview); setRevising(false); setRetryAction(null); setConflict(false); return;
      }
      const apiError = reason instanceof ApiError ? reason : null;
      setConflict(apiError?.status === 409);
      setError(reason instanceof Error ? reason.message : "跟进操作未确认");
      if (apiError && apiError.status >= 400 && apiError.status < 500) {
        setRetryAction(null);
      } else {
        setRetryAction(action);
      }
    } finally {
      setBusy(false);
    }
  }

  function submitAction(label: string, sendWithId: (requestId: string) => Promise<AssistantOperationResult>): void {
    const action: PendingAction = { requestId: crypto.randomUUID(), label, send: () => sendWithId(action.requestId) };
    void runAction(action);
  }

  function saveAgreement(event: FormEvent<HTMLFormElement>): void {
    event.preventDefault();
    const text = agreement.trim();
    if (!canSaveAgreement) return;
    let first: FollowupSetRequest["first_checkpoint"];
    if (needsTime) {
      const [date, time] = checkAt.split("T");
      try {
        const at = dateTimeToRfc3339(date, time, timezone);
        if (Date.parse(at) <= Date.now()) { setError("请选择将来的检查时间。"); return; }
        // 用户指定的是进度检查，不能据此授权届时主动联系。
        first = { kind: "progress", at, purpose: "检查事务进展", explicit_time: true };
      } catch (reason) {
        setError(reason instanceof Error ? reason.message : "检查时间无效");
        return;
      }
    }
    submitAction("保存跟进约定", (requestId) => {
      const input: FollowupSetRequest = {
        task_id: taskId,
        expected_task_version: detail?.task.version ?? taskVersion,
        expected_followup_version: arrangement?.version ?? null,
        agreement: text,
        remove_checkpoint_ids: [],
        ...(first && { first_checkpoint: first }),
        source_quote: desktopTask ? Array.from(text).slice(0, 1000).join("") : text,
        request_id: requestId,
      };
      return setTaskFollowup(taskId, input);
    });
  }

  function stop(event: MouseEvent<HTMLButtonElement>): void {
    event.preventDefault();
    if (!detail?.arrangement) return;
    submitAction("停止跟进", (requestId) => {
      const input: FollowupStopRequest = {
        task_id: taskId,
        expected_task_version: detail.task.version,
        expected_followup_version: detail.arrangement!.version,
        source_quote: "",
        request_id: requestId,
      };
      return stopTaskFollowup(taskId, input);
    });
  }

  function sendFeedback(event: React.FormEvent<HTMLFormElement>): void {
    event.preventDefault();
    const text = summary.trim();
    if (!detail?.arrangement || !text) return;
    let updates: Pick<FollowupFeedbackRequest, "scheduled_time" | "next_contact">;
    try {
      updates = {
        ...(adjustTime ? { scheduled_time: { kind: "datetime", value: draftTime(schedule, timezone) } } : {}),
        ...(adjustContact ? { next_contact: { at: draftTime(contact, timezone), purpose: nextContactPurpose.trim() } } : {}),
      };
    } catch (reason) { setError(reason instanceof Error ? reason.message : "时间无效"); return; }
    submitAction("记录进展", (requestId) => {
      const input: FollowupFeedbackRequest = {
        task_id: taskId,
        expected_task_version: detail.task.version,
        expected_followup_version: detail.arrangement!.version,
        report,
        source_quote: text,
        summary: text,
        request_id: requestId,
        ...(blocker.trim() ? { blocker: blocker.trim() } : {}),
        ...updates,
        ...(review ? { review_id: review.request_id, review_version: review.version } : {}),
      };
      return recordTaskFollowupFeedback(taskId, input);
    });
  }

  function saveNextContact(event: FormEvent<HTMLFormElement>): void {
    event.preventDefault();
    if (!detail?.arrangement) return;
    const purpose = nextContactPurpose.trim();
    if (!purpose) return;
    let at: string;
    let lowerBound: { contact_after?: string | null } = {};
    try {
      at = draftTime(contact, timezone);
      const contactAfterExists = detail.arrangement.contact_after !== null;
      if (clearContactAfter) lowerBound = { contact_after: null };
      else if (contactAfterExists || contactAfterChanged) {
        lowerBound = { contact_after: draftTime(contactAfterDraft, timezone) };
      }
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "联系时间无效");
      return;
    }
    const quote = `明确下一次联系时间为 ${at}，目的：${purpose}`;
    submitAction("保存下次联系", (requestId) => recordTaskFollowupFeedback(taskId, {
      task_id: taskId,
      expected_task_version: detail.task.version,
      expected_followup_version: detail.arrangement!.version,
      report: "updated",
      source_quote: quote,
      ...(detail.progress ? { summary: detail.progress.summary } : {}),
      next_contact: { at, purpose },
      ...lowerBound,
      request_id: requestId,
    }));
  }

  function cancelNextContact(): void {
    if (!detail?.arrangement?.next_contact) return;
    const quote = "取消已约定的下一次联系";
    submitAction("取消下次联系", (requestId) => recordTaskFollowupFeedback(taskId, {
      task_id: taskId,
      expected_task_version: detail.task.version,
      expected_followup_version: detail.arrangement!.version,
      report: "updated",
      source_quote: quote,
      ...(detail.progress ? { summary: detail.progress.summary } : {}),
      next_contact: null,
      request_id: requestId,
    }));
  }

  function clearBlocker(): void {
    if (!detail?.arrangement || !detail.progress?.blocker) return;
    const quote = "用户确认阻碍已解除";
    submitAction("解除阻碍", (requestId) => recordTaskFollowupFeedback(taskId, {
      task_id: taskId,
      expected_task_version: detail.task.version,
      expected_followup_version: detail.arrangement!.version,
      report: "updated",
      source_quote: quote,
      summary: detail.progress!.summary,
      blocker: null,
      request_id: requestId,
    }));
  }

  function retryFailed(): void {
    if (!detail?.arrangement) return;
    submitAction("重试检查", (requestId) => {
      const input: FollowupRetryRequest = {
        task_id: taskId,
        expected_task_version: detail.task.version,
        expected_followup_version: detail.arrangement!.version,
        request_id: requestId,
      };
      return retryTaskFollowup(taskId, input);
    });
  }

  const next = arrangement?.checkpoints[0];
  const retrying = retryAction !== null;
  const canSaveAgreement = !busy && !retrying && !!agreement.trim() && (!needsTime || !!checkAt);
  const isEnded = taskStatus === "completed" || taskStatus === "cancelled";

  const addTime = needsTime && <>
    <label>首次检查时间（{timezone}）
      <input type="datetime-local" required disabled={busy || retrying} value={checkAt} onChange={(event) => setCheckAt(event.target.value)} />
    </label>
    <p className="followup-details__hint">到时检查进展。需要定时通知，请使用事务提醒。</p>
  </>;
  const content = expanded && <div className="followup-details__content">
      {desktopTask && <strong className="desk-followup-title">{desktopTask.title}</strong>}
      {schedulerEnabled === false && <p className="followup-details__notice" role="status">调度器已关闭。当前可读取和修改跟进，但后台检查暂不会运行。</p>}
      {loading && !loaded && <p role="status">正在读取跟进…</p>}
      {error && <p className="followup-details__error" role="alert">{error}{conflict && <span> 请刷新后按最新版本重试。</span>}</p>}
      {conflict && <button type="button" disabled={busy} onClick={() => void reload(false, false)}>刷新最新状态</button>}
      {loaded && detail && <>
        {arrangement ? <>
          <p className="followup-details__status">{arrangement.mode === "observed" ? "事件后主动关注" : "已委托持续跟进"} · {arrangement.status === "active" ? "进行中" : "已停止"}{arrangement.status === "stopped" && arrangement.stop_reason === "task_ended" ? "（事务已结束）" : ""}</p>
          {arrangement.mode === "observed" && <p className="followup-details__hint">这是一次事件后主动关心，不代表你已委托持续跟进。</p>}
          <p><strong>跟进说明：</strong>{arrangement.agreement}</p>
          {detail.progress && <div className="followup-details__fact"><strong>最近进展</strong><p>{detail.progress.summary}</p>{detail.progress.blocker && <><p><strong>阻碍：</strong>{detail.progress.blocker}</p>{arrangement.status === "active" && <button type="button" disabled={busy} onClick={clearBlocker}>已解除阻碍</button>}</>}</div>}
          {next && <p><strong>下次检查：</strong>{new Date(next.at).toLocaleString("zh-CN", { timeZone: timezone, dateStyle: "medium", timeStyle: "short" })} · {next.purpose}</p>}
          {arrangement.next_action_reason && <p><strong>下一步：</strong>{arrangement.next_action_reason}</p>}
          {!next && arrangement.status === "active" && !arrangement.next_action_reason && <p>{arrangement.waiting === "user" ? "等待你的进展反馈。" : "当前没有排定下一次检查。"}</p>}
          {arrangement.next_contact && <p><strong>约定联系：</strong>{new Date(arrangement.next_contact.at).toLocaleString("zh-CN", { timeZone: timezone, dateStyle: "medium", timeStyle: "short" })} · {arrangement.next_contact.purpose}</p>}
          {arrangement.contact_after && <p><strong>最早可联系：</strong>{new Date(arrangement.contact_after).toLocaleString("zh-CN", { timeZone: timezone, dateStyle: "medium", timeStyle: "short" })}</p>}
          {detail.recent_contacts[0] && <p className="followup-details__fact"><strong>最近联系：</strong>{new Date(detail.recent_contacts[0].created_at).toLocaleString("zh-CN", { timeZone: timezone, dateStyle: "medium", timeStyle: "short" })} · {detail.recent_contacts[0].body}</p>}
          {detail.recent_error && <div className="followup-details__error"><strong>最近检查错误：</strong>{detail.recent_error[1]}{arrangement.status === "active" && <button type="button" disabled={busy || isEnded} onClick={retryFailed}>{busy && !retrying ? "正在处理…" : "重试最近检查"}</button>}</div>}
          {!isEnded && arrangement.status === "active" && <div className="followup-details__actions">
            <button type="button" disabled={busy} onClick={() => setEditingAgreement((value) => !value)}>{editingAgreement ? "取消修改" : arrangement.mode === "observed" ? "委托持续跟进" : "修改跟进说明"}</button>
            <button type="button" disabled={busy} onClick={stop}>停止跟进</button>
            <small>仅停止事务进度跟进，独立等待和普通提醒保留。</small>
          </div>}
          {!isEnded && arrangement.status === "stopped" && arrangement.stop_reason !== "task_ended" && <button type="button" disabled={busy} onClick={() => setEditingAgreement(true)}>{arrangement.mode === "observed" ? "恢复并委托持续跟进" : "恢复并设置"}</button>}
        </> : <p>尚未设置主动跟进。</p>}
        {!isEnded && (!arrangement || editingAgreement) && <form className="followup-details__form" onSubmit={saveAgreement}>
          <label>{arrangement?.mode === "observed" ? "持续跟进约定" : arrangement ? "跟进说明" : "跟进约定"}<textarea required maxLength={2000} value={agreement} onChange={(event) => setAgreement(event.target.value)} disabled={busy || retrying} /></label>
          {addTime || <p className="followup-details__hint">{arrangement?.mode === "observed" ? "此操作将从事件后主动关注改为委托持续跟进，现有联系时间保持。" : arrangement ? "只修改跟进说明，不会调整检查或联系时间。" : desktopTask ? "开启后，助理会按事务安排或截止时间检查进展。" : "持续跟进需要你明确委托。若事务没有截止或安排时间，请先补充检查时间。"}</p>}
          <button className="task-primary-action" type="submit" disabled={!canSaveAgreement}>{arrangement?.mode === "observed" ? "确认委托持续跟进" : arrangement?.status === "stopped" ? "恢复跟进" : arrangement ? "保存说明" : "开启跟进"}</button>
        </form>}
        {!isEnded && arrangement?.status === "active" && <details className="followup-details__feedback">
          <summary>调整下次联系</summary>
          <p className="followup-details__hint">这是明确约定的联系时间；联系下限和时间冲突时，系统会要求核对。</p>
          <form className="followup-details__form" onSubmit={saveNextContact}>
            <CalendarTimeFields label={"联系日期与时刻 · " + timezone} dateLabel="下次联系日期" timeLabel="下次联系时刻" timezone={timezone} value={contact} onChange={setContact} disabled={busy || retrying} />
            <label>联系目的<input maxLength={200} required value={nextContactPurpose} onChange={(event) => setNextContactPurpose(event.target.value)} disabled={busy || retrying} /></label>
            <CalendarTimeFields label={"最早可联系 · " + timezone} dateLabel="最早可联系日期" timeLabel="最早可联系时刻" timezone={timezone} value={contactAfterDraft} onChange={(value) => { setContactAfterDraft(value); setContactAfterChanged(true); setClearContactAfter(false); }} disabled={busy || retrying} required={false} />
            <p className="followup-details__hint">联系下限与明确联系时间冲突时，可在本次提交中一起调整。空输入不会自动清除已有下限。</p>
            {arrangement.contact_after && <button type="button" disabled={busy || retrying} onClick={() => { setContactAfterDraft({ date: "", time: "", instant: "" }); setContactAfterChanged(false); setClearContactAfter(true); }}>{clearContactAfter ? "本次会清除联系下限" : "清除最早可联系下限"}</button>}
            <button type="submit" disabled={busy || !nextContactPurpose.trim()}>保存联系时间</button>
            {arrangement.next_contact && <button type="button" disabled={busy || retrying} onClick={cancelNextContact}>取消这次联系</button>}
          </form>
        </details>}
        {!isEnded && arrangement?.status === "active" && <details className="followup-details__feedback">
          <summary>记录进展</summary>
          {review && !revising ? <CalendarReviewCard origin="web" review={review} timezone={timezone} onBusy={setBusy}
            onResolved={(result, decision) => {
              setReview(null); setRevising(false);
              if (decision !== "abandon") {
                setSummary(""); setBlocker(""); setAdjustTime(false); setAdjustContact(false);
                void reload(); onChanged(result);
              }
            }}
            onEdit={(current, slot) => {
              setReview(current); setRevising(true);
              if (slot) { setAdjustTime(true); setSchedule(timeDraft({ kind: "datetime", value: slot.start }, timezone)); }
            }} /> : <form className="followup-details__form" onSubmit={sendFeedback}>
            {review && <p>正在改选「{review.summary}」 · v{review.version} <button type="button" disabled={busy || retrying} onClick={() => setRevising(false)}>返回确认</button></p>}
            <label>反馈类型<select value={report} onChange={(event) => setReport(event.target.value as FollowupFeedbackRequest["report"])} disabled={busy || retrying}>
              <option value="updated">有新进展</option><option value="not_done">尚未完成</option><option value="completed">已完成</option><option value="cancelled">已取消</option>
            </select></label>
            <label>进展<textarea required maxLength={1000} value={summary} onChange={(event) => setSummary(event.target.value)} disabled={busy || retrying} /></label>
            <label>阻碍（可选）<textarea maxLength={1000} value={blocker} onChange={(event) => setBlocker(event.target.value)} disabled={busy || retrying} /></label>
            {taskKind === "task" && <>
              <label><input type="checkbox" checked={adjustTime} disabled={busy || retrying} onChange={(event) => setAdjustTime(event.target.checked)} />同时调整执行时间</label>
              {adjustTime && <CalendarTimeFields label={"新执行时间 · " + timezone} dateLabel="反馈执行日期" timeLabel="反馈执行时刻" timezone={timezone} value={schedule} onChange={setSchedule} disabled={busy || retrying} />}
            </>}
            <label><input type="checkbox" checked={adjustContact} disabled={busy || retrying} onChange={(event) => setAdjustContact(event.target.checked)} />同时约定下次联系</label>
            {adjustContact && <>
              <CalendarTimeFields label={"约定联系 · " + timezone} dateLabel="反馈联系日期" timeLabel="反馈联系时刻" timezone={timezone} value={contact} onChange={setContact} disabled={busy || retrying} />
              <label>本次联系目的<input required maxLength={200} value={nextContactPurpose} onChange={(event) => setNextContactPurpose(event.target.value)} disabled={busy || retrying} /></label>
            </>}
            <button type="submit" disabled={busy || retrying || !summary.trim() || (adjustContact && !nextContactPurpose.trim())}>保存进展</button>
          </form>}
        </details>}
      </>}
      {retryAction && <button type="button" disabled={busy} onClick={() => void runAction(retryAction)}>{busy ? "正在重试…" : `重试：${retryAction.label}`}</button>}
      {loaded && !detail && (desktopTask || !error) && !isEnded && <form className="followup-details__form" onSubmit={saveAgreement}>
        <label>跟进约定<textarea required maxLength={2000} value={agreement} onChange={(event) => setAgreement(event.target.value)} disabled={busy || retrying} /></label>
        {addTime || <p className="followup-details__hint">{desktopTask ? "开启后，助理会按事务安排或截止时间检查进展。" : "约定必须由用户明确授权。若事务没有截止或安排时间，请先在助理对话中补充检查时间。"}</p>}
        <button className="task-primary-action" type="submit" disabled={!canSaveAgreement}>开启跟进</button>
      </form>}
      {loaded && <button type="button" className="followup-details__refresh" disabled={busy || loading} onClick={() => void reload(false, false)}>{loading ? "正在刷新…" : "刷新跟进"}</button>}
    </div>;
  return <section className="followup-details">
    <button className="followup-details__toggle" type="button" aria-expanded={expanded} onClick={() => setExpanded((value) => !value)}>
      {desktopTask ? <>设置跟进<ChevronRight size={15} aria-hidden /></> : expanded ? "收起跟进" : "跟进设置"}
    </button>
    {expanded && desktopTask
      ? <Dialog title="跟进设置" className="desk-followup-dialog" onClose={() => { if (!busy) setExpanded(false); }}>{content}</Dialog>
      : content}
  </section>;
}
