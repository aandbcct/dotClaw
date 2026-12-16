import { useEffect, useState } from "react";
import { ApiError, getAwarenessEvent, getAwarenessReport } from "./api";
import type { AwarenessEvent, AwarenessReport, FollowupReference, WorkTarget } from "./types";
import "./followup-evidence.css";

function localTime(value: string) {
  return new Date(value).toLocaleString("zh-CN", { dateStyle: "medium", timeStyle: "short" });
}

export function EventText({ event }: { event: AwarenessEvent }) {
  const { title, text, url } = event.fields;
  const time = event.occurred_at || event.observed_at;
  return <section className="followup-evidence__event">
    {title && <strong>{title}</strong>}
    <p className="followup-evidence__note">{event.occurred_at ? "发生于" : "采集于"} <time dateTime={time}>{localTime(time)}</time></p>
    {text && <p>{text}</p>}
    {url && /^https?:\/\//i.test(url) && <a href={url} target="_blank" rel="noopener noreferrer">打开来源原文 ↗</a>}
  </section>;
}

export function FollowupEvidence({ message, onOpen, onNavigateWork }: {
  message: FollowupReference & { id: number; superseded_at?: string | null };
  onOpen?: (id: number) => void;
  onNavigateWork?: (ref: WorkTarget) => void;
}) {
  const [open, setOpen] = useState(false);
  const [report, setReport] = useState<AwarenessReport | null>(null);
  const [latest, setLatest] = useState<AwarenessEvent | null>(null);
  const [error, setError] = useState("");
  const unavailable = message.basis_status === "unavailable" || message.can_reply === false;
  useEffect(() => {
    if (!open || unavailable) {
      setReport(null); setLatest(null); setError("");
      return;
    }
    const controller = new AbortController();
    const { signal } = controller;
    void (async () => {
      try {
        const data = await getAwarenessReport(message.id, signal);
        if (signal.aborted) return;
        const currentId = data.current?.event_id;
        const current = currentId && !data.events.some((item) => item.id === currentId)
          ? await getAwarenessEvent(currentId, signal) : null;
        if (signal.aborted) return;
        setReport(data); setLatest(current); setError("");
      } catch (reason) {
        if (signal.aborted) return;
        setReport(null); setLatest(null);
        setError(reason instanceof ApiError && reason.status === 403 ? "当前无权查看依据。"
          : reason instanceof Error ? reason.message : "读取依据失败");
      }
    })();
    return () => controller.abort();
  }, [message, open, unavailable]);

  const next = report ? report.superseded_by_id : message.superseded_by_id;
  const superseded = message.superseded_at || report?.superseded_at;
  return <div className="followup-evidence">
    {superseded && <p className="followup-evidence__note">这条消息已被取代，原文保留供查阅。
      {next && onOpen && !unavailable && !error && <button type="button" onClick={() => onOpen(next)}>查看替代消息</button>}
    </p>}
    {unavailable ? <p className="followup-evidence__note">原始依据不可用。{message.can_reply ? "可以询问当时的原文。" : ""}</p>
      : message.check_id && <>
        {onNavigateWork && <button type="button" onClick={() => onNavigateWork({ kind: "check", id: message.check_id! })}>查看关联工作</button>}
        <button type="button" aria-expanded={open} onClick={() => setOpen(!open)}>{open ? "收起依据" : "查看依据与最新进展"}</button>
        {open && <div className="followup-evidence__body">
          {error ? <p role="alert">{error}</p> : !report ? <p role="status">正在读取依据…</p>
            : report.basis_status === "unavailable" ? <p>原始依据不可用。</p> : <>
              {report.summary && <><strong>当时的判断</strong><p>{report.summary}</p></>}
              {report.events.map((event) => <EventText key={event.id} event={event} />)}
              {report.suggestion && <p>当时的建议 · {report.suggestion}</p>}
              {report.current && report.current.check_id !== report.check_id && <>
                <strong>最新进展</strong>
                <p>{report.current.summary}</p>
                {latest && <EventText event={latest} />}
              </>}
              {!report.current && superseded && <p>当前结论暂不可用。</p>}
              {report.attentions.map((item) => <div key={item.id} className="followup-evidence__attention">
                <strong>{item.goal || "相关关注"}</strong> · {item.status === "active" ? "关注中" : "已结束"}
                {item.progress_summary && <p>{item.progress_summary}</p>}
                {item.next_check_at && <p>下次复查 · {localTime(item.next_check_at)}</p>}
                {item.report_at && <p>约定汇报 · {localTime(item.report_at)}</p>}
              </div>)}
              {!report.events.length && !report.attentions.length && !report.summary && <p>没有可展示的依据。</p>}
            </>}
        </div>}
      </>}
  </div>;
}
