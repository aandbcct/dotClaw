import { useEffect, useRef, useState } from "react";
import { getAssistantEpisodes, getAssistantTopics, getAssistantTurns, readAssistantHistory, searchAssistantHistory } from "./api";
import { Dialog } from "./Dialog";
import { MessageContent } from "./MessageContent";
import { AssistantTopicDetail, AssistantWorkLinks } from "./AssistantTopicDetail";
import type { AssistantEpisode, AssistantHistoryRead, AssistantHistorySearch, AssistantHistoryTarget, AssistantTopic, AssistantTurn, AssistantWorkRef } from "./types";

/** 浏览历史不改变当前交谈段或模型焦点。 */
export function AssistantHistory({ onClose, onContinue, onOpenWork, initialTopicId }: { onClose: () => void; onContinue: (ref: AssistantHistoryTarget, title: string) => void; onOpenWork: (ref: AssistantWorkRef) => void; initialTopicId?: string }) {
  const [revision, setRevision] = useState(0);
  const [tab, setTab] = useState<"episodes" | "topics" | "search">(initialTopicId ? "topics" : "episodes");
  const [episodes, setEpisodes] = useState<AssistantEpisode[]>([]);
  const [topics, setTopics] = useState<AssistantTopic[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [episodeId, setEpisodeId] = useState<string | null>(null);
  const [topicId, setTopicId] = useState<string | null>(initialTopicId || null);
  const [turns, setTurns] = useState<AssistantTurn[]>([]);
  const [turnCursor, setTurnCursor] = useState<number | null>(null);
  const [targetTurn, setTargetTurn] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const [after, setAfter] = useState("");
  const [before, setBefore] = useState("");
  const [search, setSearch] = useState<AssistantHistorySearch | null>(null);
  const [read, setRead] = useState<AssistantHistoryRead | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const sequence = useRef(0);
  const sourceSequence = useRef(0);
  const chooseContinue = (ref: AssistantHistoryTarget, title: string) => { onContinue(ref, title); onClose(); };
  useEffect(() => {
    const version = ++sequence.current; setBusy(true); setError(""); setCursor(null);
    if (tab === "search") { setBusy(false); return; }
    void (tab === "episodes" ? getAssistantEpisodes().then((page) => { if (version === sequence.current) { setEpisodes(page.items); setCursor(page.next_cursor); } }) : getAssistantTopics().then((page) => { if (version === sequence.current) { setTopics(page.items); setCursor(page.next_cursor); } }))
      .catch((failure) => { if (version === sequence.current) setError(failure instanceof Error ? failure.message : "历史读取失败"); })
      .finally(() => { if (version === sequence.current) setBusy(false); });
    return () => { sequence.current++; };
  }, [tab, revision]);
  async function more(): Promise<void> {
    if (!cursor || busy) return;
    const version = sequence.current; setBusy(true); setError("");
    try {
      if (tab === "episodes") { const page = await getAssistantEpisodes(cursor); if (version === sequence.current) { setEpisodes((current) => [...current, ...page.items]); setCursor(page.next_cursor); } }
      else { const page = await getAssistantTopics("", cursor); if (version === sequence.current) { setTopics((current) => [...current, ...page.items]); setCursor(page.next_cursor); } }
    } catch (failure) { if (version === sequence.current) setError(failure instanceof Error ? failure.message : "历史读取失败"); }
    finally { if (version === sequence.current) setBusy(false); }
  }
  async function openEpisode(id: string, turnId?: string, older?: number): Promise<void> {
    if (older === undefined) { setTurns([]); setTurnCursor(null); }
    const version = ++sourceSequence.current; setEpisodeId(id); setTopicId(null); setRead(null); setTargetTurn(turnId || null); setError(""); setBusy(true);
    try {
      const page = await getAssistantTurns(id, older);
      if (version !== sourceSequence.current) return;
      setTurns((current) => older ? [...page.items, ...current] : page.items); setTurnCursor(page.next_cursor);
    } catch (failure) { if (version === sourceSequence.current) setError(failure instanceof Error ? failure.message : "原文读取失败"); }
    finally { if (version === sourceSequence.current) setBusy(false); }
  }
  useEffect(() => { if (targetTurn) document.getElementById(`history-turn-${targetTurn}`)?.scrollIntoView({ block: "center" }); }, [turns, targetTurn]);
  async function performSearch(): Promise<void> {
    sourceSequence.current++;
    const version = ++sequence.current; setBusy(true); setError(""); setEpisodeId(null); setTopicId(null); setRead(null);
    try {
      const value = await searchAssistantHistory(query, after ? new Date(after).toISOString() : null, before ? new Date(before).toISOString() : null);
      if (version === sequence.current) setSearch(value);
    } catch (failure) { if (version === sequence.current) setError(failure instanceof Error ? failure.message : "搜索失败"); }
    finally { if (version === sequence.current) setBusy(false); }
  }
  async function openRead(target: AssistantHistoryTarget, cursor: string | null = null, append = false): Promise<void> {
    if (!append) setRead(null);
    const version = ++sourceSequence.current; setBusy(true); setError(""); setEpisodeId(null); setTopicId(null);
    try { const value = await readAssistantHistory(target, cursor); if (version === sourceSequence.current) setRead((current) => append && current ? { ...value, records: [...current.records, ...value.records] } : value); }
    catch (failure) { if (version === sourceSequence.current) setError(failure instanceof Error ? failure.message : "原文展开失败"); }
    finally { if (version === sourceSequence.current) setBusy(false); }
  }
  return <Dialog title="助理历史" className="assistant-history-dialog" onClose={onClose}>
    <nav className="history-tabs" aria-label="历史分类">{([ ["episodes", "交谈段"], ["topics", "话题"], ["search", "搜索原文与话题"] ] as const).map(([key, label]) => <button key={key} type="button" aria-pressed={tab === key} onClick={() => { sourceSequence.current++; setBusy(false); setTab(key); setEpisodeId(null); setTopicId(null); setRead(null); }}>{label}</button>)}</nav>
    {tab === "search" && <form className="history-search" onSubmit={(event) => { event.preventDefault(); void performSearch(); }}><label>关键词<input value={query} onChange={(event) => setQuery(event.target.value)} maxLength={500} /></label><label>起始时间<input type="datetime-local" value={after} onChange={(event) => setAfter(event.target.value)} /></label><label>截止时间<input type="datetime-local" value={before} onChange={(event) => setBefore(event.target.value)} /></label><button disabled={busy || !(query.trim() || after || before)}>搜索</button></form>}
    {error && <p role="alert">{error} <button type="button" onClick={() => { sourceSequence.current++; setEpisodeId(null); setTopicId(null); setRead(null); setError(""); setRevision((current) => current + 1); }}>重新读取列表</button></p>}
    {busy && <p role="status">正在读取…</p>}
    <div className="history-browser">
      <div className="history-list">
        {tab === "episodes" && episodes.map((episode) => <button type="button" key={episode.id} aria-pressed={episodeId === episode.id} onClick={() => void openEpisode(episode.id)}><strong>{episode.title}</strong><span>{new Date(episode.started_at).toLocaleString()} · {episode.turn_count} 轮</span></button>)}
        {tab === "topics" && topics.map((topic) => <button type="button" key={topic.id} aria-pressed={topicId === topic.id} onClick={() => { sourceSequence.current++; setBusy(false); setTopicId(topic.id); setEpisodeId(null); setRead(null); }}><strong>{topic.title}</strong><span>{topic.scope_text}</span><span>{topic.summary_state === "ready" ? "概要可用" : topic.summary_state === "dirty" ? "等待重新整理" : "尚无概要"}</span></button>)}
        {tab !== "search" && cursor && <button disabled={busy} type="button" onClick={() => void more()}>加载更多</button>}
        {tab === "search" && search && <>
          {search.retrieval_status.error_message && <p role="status">语义检索不可用：{search.retrieval_status.error_message}；以下为关键词结果。</p>}
          {search.items.length === 0 && <p>没有找到匹配记录。</p>}
          {search.items.map((item) => <button type="button" key={`${item.kind}:${item.id}`} onClick={() => item.kind === "topic" ? (sourceSequence.current++, setBusy(false), setTopicId(item.id), setRead(null), setEpisodeId(null)) : void openRead(item.read_target, item.read_cursor)}><strong>{item.title || "原文"}</strong><span>{item.excerpt}</span><span>{item.organized ? "已整理" : "原始记录"}</span></button>)}
          {search.truncated && <p className="muted">候选较多，请缩小关键词或时间范围。</p>}
        </>}
      </div>
      <div className="history-detail">
        {episodeId && <section aria-label="历史交谈原文"><header><h3>{episodes.find((item) => item.id === episodeId)?.title || "交谈原文"}</h3><button type="button" onClick={() => chooseContinue({ kind: "episode", id: episodeId }, episodes.find((item) => item.id === episodeId)?.title || "这段交谈")}>继续这段</button></header>
          {targetTurn && !turns.some((turn) => turn.id === targetTurn) && <p role="status">目标轮次在更早记录中，请加载更早原文。</p>}
          {turnCursor && <button type="button" disabled={busy} onClick={() => void openEpisode(episodeId, targetTurn || undefined, turnCursor)}>加载更早原文</button>}
          {turns.map((turn) => <article id={`history-turn-${turn.id}`} key={turn.id} className={`history-turn ${targetTurn === turn.id ? "message--highlight" : ""}`}><header><time>{new Date(turn.accepted_at).toLocaleString()}</time><span>{turn.outcome || "尚未结束"}</span></header><h4>你</h4><p className="history-original">{turn.user_text}</p>{turn.reply_to_notification && <p className="muted">回复跟进：{turn.reply_to_notification.title}</p>}<h4>dotClaw</h4>{turn.assistant_text !== null ? <MessageContent content={turn.assistant_text} /> : <p className="muted">暂无终态回答</p>}{turn.error_message && <p role="status">{turn.error_message}</p>}<AssistantWorkLinks items={turn.work_refs} onOpenWork={onOpenWork} /><button type="button" onClick={() => chooseContinue({ kind: "turn", id: turn.id }, "这轮交谈")}>继续这轮</button></article>)}
        </section>}
        {topicId && <AssistantTopicDetail key={topicId} id={topicId} onContinue={chooseContinue} onOpenEpisode={(id, turn) => void openEpisode(id, turn)} onOpenWork={onOpenWork} />}
        {read && <section aria-label="搜索原文"><button type="button" onClick={() => chooseContinue(read.target, "搜索到的历史")}>继续这项历史</button>{read.records.map((record, index) => <article key={`${record.ref.turn_id}:${index}`} className="history-source"><header>{record.ref.role === "user" ? "你" : "dotClaw"} · {new Date(record.accepted_at).toLocaleString()}<button type="button" onClick={() => void openEpisode(record.episode_id, record.ref.turn_id)}>查看交谈段</button></header><p className="history-original">{record.text}</p></article>)}{read.next_cursor && <button type="button" disabled={busy} onClick={() => void openRead(read.target, read.next_cursor, true)}>继续展开原文</button>}</section>}
        {!episodeId && !topicId && !read && <p className="muted">选择交谈段、话题或搜索结果查看。浏览不会改变当前对话。</p>}
      </div>
    </div>
  </Dialog>;
}
