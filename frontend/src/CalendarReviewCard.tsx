import { useEffect, useRef, useState } from "react";
import { ApiError, getCalendarReview, presentCalendarReview, resolveCalendarReview } from "./api";
import { Coverage } from "./CalendarSummary";
import { showDuration, showInterval } from "./calendarTime";
import type { AssistantOperationResult, CalendarChange, CalendarCheck, CalendarDecision, CalendarInterval, CalendarReview, CalendarSlots } from "./types";
import "./calendar.css";

const labels: Record<CalendarDecision, string> = {
  accept_change: "接受这版变更", accept_overlap: "保留所列重叠及风险", accept_risk: "接受所列时间风险", abandon: "放弃本次请求",
};

export function webReviewFromError(error: unknown): CalendarReview | null {
  if (!(error instanceof ApiError) || error.status !== 409) return null;
  const item = error.details as CalendarReview | undefined;
  return item?.origin === "web" && item.request_id && item.display_digest && Number.isInteger(item.version)
    && [item.changes, item.conflicts, item.risks, item.alternatives, item.decisions].every(Array.isArray) ? item : null;
}

export function CalendarChanges({ changes, timezone, onOpen }: {
  changes: CalendarChange[]; timezone?: string; onOpen?: (taskId: string) => void;
}) {
  return <ol className="calendar-changes">{changes.map((change, index) => <li key={index}>
    <strong>{onOpen && change.task_id ? <button type="button" onClick={() => onOpen(change.task_id!)}>{change.title}</button> : change.title}</strong>
    {(change.before_version || change.after_version) && <small>事务版本 · {change.before_version ? "v" + change.before_version : "新建"}{change.after_version && " → v" + change.after_version}</small>}
    <span>原安排 · {change.before ? showInterval(change.before, timezone) : "无"}</span>
    <span>新安排 · {change.after ? showInterval(change.after, timezone) : "无"}</span>
    {change.after && <span>时长 · {showDuration(change.after)}</span>}
    {change.reason && <span>{change.reason}</span>}
  </li>)}</ol>;
}

export function CalendarReviewContent({ review, timezone = review.timezone, onChoose, slots }: {
  review: CalendarReview | CalendarCheck; timezone?: string; slots?: CalendarSlots; onChoose?: (alternative: CalendarInterval) => void;
}) {
  return <>
    {"summary" in review ? <strong>{review.summary} · v{review.version}</strong> : <>
      <strong>日程检查 · 尚未保存</strong>
      {review.violations.map((text, i) => <p className="calendar-warning" key={i}>无法安排 · {text}</p>)}
    </>}
    {review.impacts?.map((text, i) => <p key={i}>联动 · {text}</p>)}
    {slots && <Coverage sources={slots.coverage} timezone={slots.timezone} />}
    <CalendarChanges changes={review.changes} timezone={timezone} />
    {review.conflicts.map((item, index) => <p key={index} className="calendar-warning">{review.changes.length > 1 && review.changes.find((change) => change.task_id === item.target_id)?.title} 与「{item.title}」重叠 · {showInterval(item, timezone)}</p>)}
    {review.risks.map((risk, index) => <p key={index} className="calendar-warning">风险 · {risk}</p>)}
    {review.alternatives.map((slot, index) => <p key={index}>备选 {index + 1} · {showInterval(slot, timezone)}
      {slots?.candidates.find((candidate) => candidate.start === slot.start && candidate.end === slot.end)?.reasons.map((reason, i) =>
        <span key={i}> · {reason}</span>)}
      {onChoose && <button type="button" onClick={() => onChoose(slot)}>改选此时段</button>}
    </p>)}
  </>;
}

type ReviewProps = { review: CalendarReview; timezone?: string } & (
  | { origin: "tool"; runId: string; suggestion?: boolean; slots?: CalendarSlots }
  | { origin: "web"; onResolved: (result: AssistantOperationResult, decision: CalendarDecision) => void;
      onEdit?: (review: CalendarReview, slot?: CalendarInterval) => void; onBusy?: (busy: boolean) => void }
);

export function CalendarReviewCard(props: ReviewProps) {
  const { review } = props;
  if (review.origin !== props.origin || (props.origin === "tool" && review.run_id !== props.runId)) return null;
  return <PresentedReview key={review.request_id + ":" + review.version + ":" + review.display_digest} {...props} />;
}

function PresentedReview(props: ReviewProps) {
  const [review, setReview] = useState(props.review);
  const [presented, setPresented] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [invalid, setInvalid] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [pending, setPending] = useState<{ decision: CalendarDecision; key: string } | null>(null);
  const card = useRef<HTMLElement>(null);
  const presentationKey = useRef("");
  const web = props.origin === "web" ? props : null;
  const suggestion = props.origin === "tool" && props.suggestion;
  const group = suggestion && review.changes.length > 1;

  useEffect(() => {
    let current = true, started = false;
    const present = () => {
      const element = card.current;
      if (!current || started || !element?.isConnected || document.hidden || element.closest("[hidden], [inert], details:not([open]), dialog:not([open])")) return;
      started = true;
      presentationKey.current ||= crypto.randomUUID();
      void presentCalendarReview(review, presentationKey.current).then((response) => {
        if (!current) return;
        if (!response.presented) throw new Error("未能登记这版展示，请重试。");
        setPresented(true);
        setError("");
      }).catch((reason) => {
        if (!current) return;
        if (reason instanceof ApiError && [403, 404, 409].includes(reason.status)) setInvalid(true);
        setError(reason instanceof Error ? reason.message : "登记展示失败");
      });
    };
    // 等外层对话框完成挂载，隐藏页签恢复可见后再登记。
    queueMicrotask(present);
    const details = card.current?.closest("details");
    details?.addEventListener("toggle", present);
    document.addEventListener("visibilitychange", present);
    return () => {
      current = false;
      details?.removeEventListener("toggle", present);
      document.removeEventListener("visibilitychange", present);
    };
  }, [review, attempt]);

  function replaceReview(next: CalendarReview) {
    if (next.request_id !== review.request_id || next.origin !== props.origin || (props.origin === "tool" && next.run_id !== props.runId)) {
      throw new Error("待决归属已变化，请从原入口重新打开。");
    }
    setPresented(false); setInvalid(false); setPending(null); setError("");
    presentationKey.current = "";
    setReview(next);
  }

  async function refresh() {
    setBusy(true);
    try { replaceReview(await getCalendarReview(review.request_id)); }
    catch (reason) { setInvalid(true); setError(reason instanceof Error ? reason.message : "读取最新待决失败"); }
    finally { setBusy(false); }
  }

  async function decide(decision: CalendarDecision) {
    if (!web || !presented || invalid || busy) return;
    const action = pending || { decision, key: crypto.randomUUID() };
    setPending(action); setBusy(true); web.onBusy?.(true); setError("");
    try {
      const result = await resolveCalendarReview(review, action.decision, action.key);
      setPending(null);
      if (result.outcome !== "succeeded") {
        setInvalid(true); setError(result.error?.message || "未能完成这次变更，请重新核对。");
      } else web.onResolved(result, action.decision);
    } catch (reason) {
      const next = webReviewFromError(reason);
      if (next && next.request_id === review.request_id) replaceReview(next);
      else if (reason instanceof ApiError && reason.status < 500) { setPending(null); setInvalid(true); }
      setError(reason instanceof Error ? reason.message : "提交结果未知，请按原请求重试。");
    } finally { setBusy(false); web.onBusy?.(false); }
  }

  return <section ref={card} aria-label={group ? "日程试排" : suggestion ? "空闲时段建议" : "日程待确认"} className="calendar-card">
    {!invalid && <>
      <CalendarReviewContent review={review} timezone={props.timezone} slots={props.origin === "tool" ? props.slots : undefined} onChoose={presented && !busy && !pending && web?.onEdit ? (slot) => web.onEdit!(review, slot) : undefined} />
      <p>{group ? "试排未改动事务，安排时会重新核对。" : suggestion ? "本次仅查询空闲，尚未安排。安排时会重新核对。" : "当前请求尚未执行，原安排和提醒仍有效。"}</p>
      {web ? <div className="calendar-actions">
        {pending ? <button type="button" disabled={busy} onClick={() => void decide(pending.decision)}>{busy ? "提交中…" : "按原请求重试"}</button> : <>
          {review.decisions.map((decision) => <button type="button" disabled={!presented || busy} key={decision} onClick={() => void decide(decision)}>{labels[decision]}</button>)}
          {web.onEdit && <button type="button" disabled={!presented || busy} onClick={() => web.onEdit!(review)}>改选时间</button>}
        </>}
      </div> : <p>{presented
        ? group ? "请在助理对话中说明要安排的事项。" : suggestion ? "请在助理对话中说明要安排的时段。" : "请在助理对话中说明你的选择。" + review.decisions.map((decision) => labels[decision]).join("、")
        : "正在登记展示，请稍后再回复。"}</p>}
    </>}
    {error && <p role="alert">{error}</p>}
    {invalid ? suggestion ? <p>此建议已不可用，请在对话中重新查询空闲。</p>
      : <button type="button" disabled={busy} onClick={() => void refresh()}>重新读取待决</button>
      : error && !presented && <button type="button" onClick={() => { setError(""); setAttempt((n) => n + 1); }}>重试登记展示</button>}
  </section>;
}
