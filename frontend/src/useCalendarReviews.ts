import { useEffect, useState } from "react";
import { listCalendarReviews } from "./api";
import type { AssistantRunResults, CalendarReview, DisplayMessage } from "./types";

/** 回执只用来触发重读。以本人当前待决为准，旧运行快照不能恢复已失效的确认。 */
export function useCalendarReviews(enabled: boolean, messages: DisplayMessage[], results: AssistantRunResults[]) {
  const [reviews, setReviews] = useState<CalendarReview[]>([]);
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);
  const runIds = messages.filter((message) => message.role === "assistant" && !message.pending && !message.background_execution_id)
    .flatMap((message) => message.run_ids || []);
  const key = enabled && runIds.length ? JSON.stringify([runIds, results.flatMap((run) => run.operations.map((op) =>
    [op.operation_key, op.result.calendar_review?.version, op.result.calendar_review?.display_digest]))]) : "";
  function retry() { setAttempt((value) => value + 1); }

  useEffect(() => {
    if (!key) { setReviews([]); setError(""); return; }
    let active = true;
    void listCalendarReviews("tool").then(({ items }) => {
      if (!active) return;
      setReviews(items.filter((item) => item.origin === "tool" && item.run_id && runIds.includes(item.run_id)));
      setError("");
    }).catch((reason) => {
      if (!active) return;
      setReviews([]); setError(reason instanceof Error ? reason.message : "读取日程待决失败");
    });
    window.addEventListener("focus", retry);
    window.addEventListener("online", retry);
    return () => {
      active = false;
      window.removeEventListener("focus", retry);
      window.removeEventListener("online", retry);
    };
  }, [key, attempt]);
  return { reviews, error, retry };
}
