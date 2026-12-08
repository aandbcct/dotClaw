import { useEffect, useRef, useState } from "react";
import { backgroundArtifactDownloadUrl, getAssistantTopic, getAssistantTopicSources, retryAssistantTopicIndex } from "./api";
import { MessageContent } from "./MessageContent";
import type { AssistantHistoryTarget, AssistantReadRecord, AssistantTopicDetail as TopicDetail, AssistantWorkRef } from "./types";

export function AssistantWorkLinks({ items, onOpenWork }: { items: AssistantWorkRef[]; onOpenWork: (ref: AssistantWorkRef) => void }) {
  const labels = { personal_task: "事务", reminder: "提醒", background_job: "后台任务", background_execution: "后台执行", artifact: "产物" };
  return <div className="history-work-links">{items.map((item) => item.kind === "artifact"
    ? <a key={`${item.kind}:${item.entity_id}`} href={backgroundArtifactDownloadUrl(item.entity_id)}>下载产物</a>
    : item.kind === "reminder" && !item.task_id ? <span key={`${item.kind}:${item.entity_id}`}>提醒已删除或不可用</span>
    : <button key={`${item.kind}:${item.entity_id}`} type="button" onClick={() => onOpenWork(item)}>{labels[item.kind]} · {item.entity_id}</button>)}</div>;
}

/** 话题概要与精确来源只读呈现，继续引用在发送时生效。 */
export function AssistantTopicDetail({ id, onContinue, onOpenEpisode, onOpenWork }: { id: string; onContinue: (ref: AssistantHistoryTarget, title: string) => void; onOpenEpisode: (id: string, turnId?: string) => void; onOpenWork: (ref: AssistantWorkRef) => void }) {
  const [revision, setRevision] = useState(0);
  const [detail, setDetail] = useState<TopicDetail | null>(null);
  const [sources, setSources] = useState<AssistantReadRecord[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [indexMessage, setIndexMessage] = useState("");
  const generation = useRef(0);
  useEffect(() => {
    const version = ++generation.current;
    setDetail(null); setSources([]); setCursor(null); setError(""); setIndexMessage("");
    void Promise.all([getAssistantTopic(id), getAssistantTopicSources(id)]).then(([topic, page]) => {
      if (version !== generation.current) return;
      setDetail(topic); setSources(page.items); setCursor(page.next_cursor);
    }).catch((failure) => { if (version === generation.current) setError(failure instanceof Error ? failure.message : "话题读取失败"); });
    return () => { generation.current++; };
  }, [id, revision]);
  async function more(): Promise<void> {
    if (!cursor || busy) return;
    const version = generation.current; setBusy(true); setError("");
    try { const page = await getAssistantTopicSources(id, cursor); if (version === generation.current) { setSources((current) => [...current, ...page.items]); setCursor(page.next_cursor); } }
    catch (failure) { if (version === generation.current) setError(failure instanceof Error ? failure.message : "来源读取失败"); }
    finally { if (version === generation.current) setBusy(false); }
  }
  async function retryIndex(): Promise<void> {
    setBusy(true); setIndexMessage("");
    try { await retryAssistantTopicIndex(id); setIndexMessage("已安排重新索引，不会重跑整理或用户工作"); }
    catch (failure) { setError(failure instanceof Error ? failure.message : "索引重试失败"); }
    finally { setBusy(false); }
  }
  return <section className="assistant-topic-detail" aria-label="话题详情">
    {error && <p role="alert">{error} <button type="button" onClick={() => setRevision((current) => current + 1)}>重新读取话题</button></p>}
    {!detail && !error && <p role="status">正在读取话题…</p>}
    {detail && <>
      <header><h3>{detail.title}</h3><button type="button" onClick={() => onContinue({ kind: "topic", id }, detail.title)}>继续这个话题</button></header>
      <p className="muted">{detail.scope_text}</p>
      {detail.summary_state !== "ready" && <p role="status">{detail.summary_state === "dirty" ? "来源已更正，概要正在重新整理。" : "概要尚未整理。"}</p>}
      {detail.summary_state === "ready" && detail.summary && <div className="topic-summary">
        {detail.summary.goal && <section><h4>目标</h4><MessageContent content={detail.summary.goal.text} /></section>}
        {([ ["confirmed", "已确认"], ["proposals", "建议"], ["open_questions", "待明确"] ] as const).map(([key, title]) => detail.summary![key].length > 0 && <section key={key}><h4>{title}</h4><ul>{detail.summary![key].map((item, index) => <li key={index}><MessageContent content={item.text} /></li>)}</ul></section>)}
      </div>}
      <p className="muted">已覆盖 {detail.coverage.covered_fragments} / {detail.coverage.linked_fragments} 条关联片段 · 全局待整理 {detail.coverage.global_unorganized_turns} 轮</p>
      <AssistantWorkLinks items={detail.work_refs} onOpenWork={onOpenWork} />
      <h4>相关原文</h4>
      {sources.map((source, index) => <article className="history-source" key={`${source.ref.turn_id}:${source.ref.role}:${source.ref.start_char}:${index}`}>
        <header><span>{source.ref.role === "user" ? "你" : "dotClaw"} · {new Date(source.accepted_at).toLocaleString()}</span><button type="button" onClick={() => onOpenEpisode(source.episode_id, source.ref.turn_id)}>查看交谈段</button></header>
        <p className="history-original">{source.text}</p>
        <button type="button" onClick={() => onContinue({ kind: "turn", id: source.ref.turn_id }, "引用这轮原文")}>继续这轮</button>
      </article>)}
      {cursor && <button type="button" disabled={busy} onClick={() => void more()}>加载更多来源</button>}
      {detail.summary_state === "ready" && <button type="button" disabled={busy} onClick={() => void retryIndex()}>重试语义索引</button>}
      {indexMessage && <p role="status">{indexMessage}</p>}
    </>}
  </section>;
}
