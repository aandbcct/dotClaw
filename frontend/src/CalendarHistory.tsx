import { useEffect, useRef, useState } from "react";
import { ApiError, getCalendarReceipt, getCalendarReview, listCalendarReceipts, listCalendarReviews, reselectCalendarTime, undoCalendarReceipt } from "./api";
import { CalendarChanges, CalendarReviewCard, webReviewFromError } from "./CalendarReviewCard";
import { CalendarTimeFields } from "./CalendarTimeFields";
import { draftTime, showDuration, timeDraft, type TimeDraft } from "./calendarTime";
import { Dialog } from "./Dialog";
import type { AssistantOperationResult, CalendarDecision, CalendarReceipt, CalendarReview, PersonalTask } from "./types";

export function CalendarHistory({ revision, timezone, onOpen, onResolved, receiptId }: {
  receiptId?: string | null; revision: number; timezone: string; onOpen: (id: string) => void;
  onResolved: (result: AssistantOperationResult | PersonalTask, decision?: CalendarDecision | "reselect") => void;
}) {
  const [reviews, setReviews] = useState<CalendarReview[]>([]);
  const [review, setReview] = useState<CalendarReview | null>(null);
  const [receipts, setReceipts] = useState<CalendarReceipt[] | null>(null);
  const [receipt, setReceipt] = useState<CalendarReceipt | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [listError, setListError] = useState("");
  const [retry, setRetry] = useState(0);
  const operation = useRef("");
  const [start, setStart] = useState<TimeDraft | null>(null);
  const selection = useRef<{ value: string; key: string } | null>(null);

  useEffect(() => {
    let active = true;
    setReviews([]); setListError("");
    void listCalendarReviews("web").then(({ items }) => {
      if (active) setReviews(items.filter((item) => item.origin === "web"));
    }).catch((reason) => { if (active) setListError(reason instanceof Error ? reason.message : "无法读取待决日程"); });
    return () => { active = false; };
  }, [revision, retry]);

  function close() {
    setStart(null); setReview(null); setReceipts(null); setReceipt(null); setError(""); setRetry((n) => n + 1);
  }

  async function openReview(id: string) {
    setBusy(true); setError("");
    try {
      const current = await getCalendarReview(id);
      if (current.origin !== "web" || current.request_id !== id) throw new Error("此请求需从原入口处理。");
      setReview(current);
    } catch (reason) {
      if (reason instanceof ApiError && (reason.status === 403 || reason.status === 404)) {
        setReviews((items) => reason.status === 403 ? [] : items.filter((item) => item.request_id !== id));
      }
      setError(reason instanceof Error ? reason.message : "读取待决失败");
    }
    finally { setBusy(false); }
  }

  async function reselect(current: CalendarReview, time: TimeDraft) {
    setBusy(true); setError("");
    try {
      const value = draftTime(time, timezone);
      if (selection.current?.value !== value) selection.current = { value, key: crypto.randomUUID() };
      const result = await reselectCalendarTime(current, value, selection.current.key);
      close(); onResolved(result, "reselect");
    } catch (reason) {
      const next = webReviewFromError(reason);
      if (next && next.request_id === current.request_id) { setStart(null); setReview(next); }
      else setError(reason instanceof Error ? reason.message : "改选结果未知，请按原操作重试。");
    } finally { setBusy(false); }
  }

  async function openReceipts(id?: string) {
    setBusy(true); setError(""); setReceipt(null);
    try {
      if (id) {
        const current = await getCalendarReceipt(id);
        if (current.receipt_id !== id) throw new Error("回执已变化，请重新读取。");
        setReceipt(current); operation.current = "";
      } else setReceipts((await listCalendarReceipts()).items);
    } catch (reason) {
      if (reason instanceof ApiError && (reason.status === 403 || reason.status === 404)) setReceipts(null);
      setError(reason instanceof Error ? reason.message : "读取回执失败");
    }
    finally { setBusy(false); }
  }

  async function undo(current: CalendarReceipt) {
    setBusy(true); setError("");
    operation.current ||= crypto.randomUUID();
    try {
      const result = await undoCalendarReceipt(current.receipt_id, operation.current);
      if (result.calendar_review?.origin === "web") {
        setReceipts(null); setReceipt(null); setReview(result.calendar_review); return;
      }
      if (result.outcome !== "succeeded") { setError(result.error?.message || "撤销未完成"); setReceipt(null); return; }
      close(); onResolved(result);
    } catch (reason) {
      const next = webReviewFromError(reason);
      if (next) { setReceipts(null); setReceipt(null); setReview(next); }
      else {
        if (reason instanceof ApiError && reason.status < 500) { setReceipt(null); setReceipts(null); }
        setError(reason instanceof Error ? reason.message : "撤销结果未知，请按原操作重试。");
      }
    } finally { setBusy(false); }
  }

  return <div className="calendar-history">
    {receiptId && <button type="button" disabled={busy} onClick={() => void openReceipts(receiptId)}>查看本次回执</button>}
    <button type="button" disabled={busy} onClick={() => void openReceipts()}>日程回执与撤销</button>
    {reviews.map((item) => <button type="button" className="calendar-warning" disabled={busy} key={item.request_id} onClick={() => void openReview(item.request_id)}>待确认 · {item.summary}</button>)}
    {listError && <p role="alert">读取待决日程失败 · {listError} <button type="button" onClick={() => setRetry((n) => n + 1)}>重试读取待决</button></p>}
    {!review && !receipts && !receipt && error && <p role="alert">{error}</p>}
    {review && <Dialog title="核对日程" onClose={() => { if (!busy) close(); }}>
      {start ? <form className="calendar-form" onSubmit={(event) => { event.preventDefault(); void reselect(review, start); }}>
        <strong>{review.changes[0].title} · 改选时间</strong>
        <p>仅更改开始时刻，保持原时长 {showDuration(review.changes[0].after!)}。保存时重新检查冲突。</p>
        <CalendarTimeFields label="开始" dateLabel="改选日期" timeLabel="改选时刻" timezone={timezone}
          value={start} onChange={setStart} disabled={busy} />
        {error && <p role="alert">{error}</p>}
        <div className="calendar-actions">
          <button type="button" disabled={busy} onClick={() => { setStart(null); setError(""); }}>返回原请求</button>
          <button type="submit" disabled={busy} className="primary-button">保存新时段</button>
        </div>
      </form> : <CalendarReviewCard origin="web" timezone={timezone} review={review} onBusy={setBusy}
        onEdit={review.reselect ? (current, slot) => {
          selection.current = null; setReview(current);
          setStart(timeDraft({ kind: "datetime", value: (slot || current.changes[0].after!).start }, timezone));
        } : undefined}
        onResolved={(result, decision) => { close(); onResolved(result, decision); }} />}
    </Dialog>}
    {(receipts || receipt) && <Dialog title="日程回执与撤销" onClose={() => { if (!busy) close(); }}>
      {receipts?.length === 0 && <p>暂无可查看的日程回执。</p>}
      {receipt ? <>
        <strong>{receipt.summary}</strong>
        <p>操作时的快照 · {receipt.receipt_id}</p>
        <CalendarChanges changes={receipt.changes} timezone={receipt.timezone || timezone} onOpen={busy ? undefined : (id) => { close(); onOpen(id); }} />
        {receipt.impacts?.map((impact, i) => <p key={i}>联动 · {impact}</p>)}
        {receipt.can_undo ? <>
          <p>撤销会取消本次新建项，或把改期项恢复到原时段。整组一起办理，若之后有其他变更会重新核对。已触发的提醒、已发送的消息与已停止的跟进无法恢复。</p>
          <button type="button" disabled={busy} className="danger-button" onClick={() => void undo(receipt)}>确认撤销这次安排</button>
        </> : <p>此操作不可撤销。</p>}
        <button type="button" disabled={busy} onClick={() => void openReceipts()}>返回回执列表</button>
      </> : receipts?.map((item) => <button className="calendar-receipt" type="button" key={item.receipt_id} disabled={busy} onClick={() => void openReceipts(item.receipt_id)}>
        {item.summary} · {item.can_undo ? "查看撤销范围" : "查看详情"}
      </button>)}
      {error && <p role="alert">{error}</p>}
    </Dialog>}
  </div>;
}
