import { useEffect, useLayoutEffect, useRef, useState, type ReactNode, type KeyboardEvent } from "react";
import { ArrowUp, ListChecks, Paperclip, MessageSquareText, Quote, SlidersHorizontal, Square, X } from "lucide-react";
import { desktopConnected } from "./desktop/transport";
import { CopyButton, MessageContent } from "./MessageContent";
import { RunActivityPanel } from "./RunActivityPanel";
import { useConversationScroll } from "./useConversationScroll";
import { CalendarReviewCard } from "./CalendarReviewCard";
import { AssistantResults } from "./AssistantResults";
import { AssistantFollowupMessage } from "./AssistantFollowupMessage";
import { MediaDialog, type CreateMediaSession } from "./MediaDialog";
import { ReadAloud, VoiceInput } from "./VoiceControls";
import type { ApiError } from "./api";
import type { CalendarReview, CalendarSlots, AssistantRunResults, DisplayMessage, RunActivity, RunPhase, FollowupMessage, WorkTarget } from "./types";
import type { AssistantPreviewState } from "./useAssistantResults";

export interface ConversationPanelProps {
  messages: DisplayMessage[]; phase: RunPhase; activity: RunActivity | null;
  activitiesByRunId: Record<string, RunActivity>; activeMessageId: string | null;
  abandoningRunId: string | null; loading: boolean; error: string; detached: boolean;
  busy: boolean; streaming: boolean; conversationKey?: string; header: ReactNode;
  wakeRevision?: number; modelPicker?: ReactNode;
  modalOpen?: boolean; creating?: boolean; extraHint?: ReactNode; inputReference?: ReactNode;
  onSubmit: () => void | Promise<void>; onStop: () => void;
  onLoadRun: (runId: string) => void; onCheckStatus: (runId?: string) => void;
  onAbandon: (messageId: string, runId: string) => void;
  onControl: (messageId: string, runId: string, action: "approve" | "reject" | "delegation" | "resume") => void;
  renderSources?: (message: DisplayMessage) => ReactNode;
  assistantMode?: boolean;
  mediaModel?: string;
  mediaDisabled?: boolean;
  createMediaSession?: CreateMediaSession;
  active?: boolean;
  resetErrorKey?: number;
  ready?: boolean;
  statusMessage?: string;
  draft: string;
  setDraft: (value: string, targetId?: string) => void;
  storageFailed: boolean;
  onFocusTask?: (taskId: string) => void;
  results?: AssistantRunResults[];
  calendarReviews?: CalendarReview[];
  resultErrors?: Array<{ runId: string; message: string }>;
  resultsLoading?: boolean;
  onRetryResults?: (runId: string) => void;
  assistantPreviewFor?: (runId: string, callId: string) => AssistantPreviewState | null;
  onRetryAssistantPreview?: (runId: string) => void;
  targetMessage?: string | null;
  targetMessageRevision?: number;
  highlight?: string | null;
  onTargetMessageHandled?: () => void;
  onHighlighted?: (id: string) => void;
  onRetryEntry?: () => void;
  showRetryEntry?: boolean;
  externalError?: string;
  followupMessages?: FollowupMessage[];
  replyReference?: { notificationId: number; title: string; body: string } | null;
  onReplyToFollowup?: (notificationId: number, title: string) => void;
  onClearReplyReference?: () => void;
  onNavigateWork?: (ref: WorkTarget) => void;
  onJumpToFollowup?: (notificationId: number) => void;
  followupRevision?: number;
  onFollowupDenied?: (id: number, error: ApiError) => void;
  onOpenFollowupSettings?: () => void;
  onLoadOlderFollowups?: () => void;
  canLoadOlderFollowups?: boolean;
  loadingFollowups?: boolean;
}

/** 只接收对话资料与操作回调，不持有会话或智能体持久化对象。 */
export function ConversationPanel(props: ConversationPanelProps) {
  const {
    messages, phase, activity, activitiesByRunId, activeMessageId, abandoningRunId, loading, error, detached,
    busy, streaming, header, conversationKey, modalOpen = false, creating = false, extraHint, inputReference, onSubmit, onStop,
    onLoadRun, onCheckStatus, onAbandon, onControl, renderSources,
    assistantMode = false, active = true, ready = true, statusMessage = "", draft, setDraft, storageFailed,
    onFocusTask, results = [], resultErrors = [], resultsLoading = false, onRetryResults,
    assistantPreviewFor, onRetryAssistantPreview, targetMessage, targetMessageRevision = 0,
    highlight, onTargetMessageHandled, onHighlighted, onRetryEntry, showRetryEntry = false,
    externalError = "", followupMessages = [], replyReference = null, onReplyToFollowup,
    onClearReplyReference, onJumpToFollowup, onNavigateWork, onOpenFollowupSettings, onLoadOlderFollowups,
    canLoadOlderFollowups = false, loadingFollowups = false,
  } = props;
  // 空档建议和多项试排只存在于该轮查询结果中，不纳入待确认请求。
  const suggestions = results.flatMap((run) => run.operations.flatMap(({ result, origin, run_id }) => {
    const card = result.calendar_suggestion;
    if (origin === "web" || result.outcome !== "succeeded" || run_id !== run.run_id ||
        card?.origin !== "tool" || card.run_id !== run_id) return [];
    const data = result.data as CalendarSlots | null;
    const slots = data?.kind === "calendar_slots" ? data : undefined;
    if (slots && (!slots.coverage.length || slots.coverage.some((source) => source.status !== "complete"))) return [];
    return [{ card, slots }];
  }));
  const desktop = desktopConnected();
  const handledWake = useRef(0);
  const composing = useRef(false);
  const owner = assistantMode ? "assistant" : conversationKey || "new";
  const scope = (id: string) => JSON.stringify([id, props.resetErrorKey]);
  const [media, setMedia] = useState<{ scope: string; files: File[] } | null>(null);
  if (media && (!active || media.scope !== scope(owner))) setMedia(null);
  useLayoutEffect(() => {
    // 弹窗初始化时已接收文件，父级仅保留会话归属。
    if (media?.files.length) setMedia({ scope: media.scope, files: [] });
  }, [media]);
  const mediaDisabled = !ready || busy || loading || creating || props.mediaDisabled;
  function openMedia(files: File[]) {
    if (active && !mediaDisabled) setMedia({ scope: scope(owner), files });
  }
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const detailsButtonRef = useRef<HTMLButtonElement>(null);
  const resultsButtonRef = useRef<HTMLButtonElement>(null);
  const [sidebar, setSidebar] = useState<"followups" | "results" | null>(null);
  const { conversationRef, onScroll, scrollToBottom, awayFromBottom, hasNewContent, readingError } = useConversationScroll(conversationKey, messages, desktop ? active && !loading : undefined);
  useEffect(() => { if (active && ready && !conversationKey) inputRef.current?.focus(); }, [active, conversationKey, ready]);
  useEffect(() => {
    if (!active || !props.wakeRevision || props.wakeRevision === handledWake.current || modalOpen) return;
    if (sidebar && window.innerWidth < 1040) { closeSidebar(); return; }
    const focus = ready ? inputRef.current : inputRef.current?.form?.querySelector<HTMLButtonElement>(".assistant-pending-request button:enabled");
    if (focus) { focus.focus(); handledWake.current = props.wakeRevision; }
  }, [active, ready, modalOpen, props.wakeRevision, sidebar, streaming]);
  function closeSidebar(): void {
    setSidebar(null);
    if (/^followup-message-\d+$/.test(targetMessage || "")) onTargetMessageHandled?.();
  }
  function toggleSidebar(next: "followups" | "results"): void {
    if (sidebar === next) { closeSidebar(); return; }
    if (/^followup-message-\d+$/.test(targetMessage || "")) onTargetMessageHandled?.();
    setSidebar(next);
  }
  useEffect(() => {
    if (!assistantMode || !active || !sidebar || modalOpen || media) return;
    const onKeyDown = (event: globalThis.KeyboardEvent) => {
      if (event.key === "Escape" && !document.querySelector("dialog[open]")) { closeSidebar(); (!desktop && sidebar === "results" ? resultsButtonRef : detailsButtonRef).current?.focus(); }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [assistantMode, active, sidebar, modalOpen, media]);
  useEffect(() => {
    if (!targetMessage || loading || !active) return;
    const followupMatch = /^followup-message-(\d+)$/.exec(targetMessage);
    if (followupMatch) {
      if (sidebar !== "followups") { setSidebar("followups"); return; }
      const element = document.getElementById(targetMessage);
      const panel = document.querySelector<HTMLElement>(".assistant-followups-content");
      if (!element || !panel) return;
      panel.scrollTop += element.getBoundingClientRect().top - panel.getBoundingClientRect().top;
      onHighlighted?.(targetMessage);
      onTargetMessageHandled?.();
      return;
    }
    const element = document.getElementById(targetMessage) || document.getElementById(`message-${targetMessage}`);
    if (!element) return;
    const conversation = conversationRef.current;
    if (!conversation) return;
    const targetBounds = element.getBoundingClientRect();
    const conversationBounds = conversation.getBoundingClientRect();
    conversation.scrollTop += targetBounds.top - conversationBounds.top - (conversation.clientHeight - targetBounds.height) / 2;
    onHighlighted?.(targetMessage);
    onTargetMessageHandled?.();
  }, [targetMessage, targetMessageRevision, loading, messages, followupMessages, onHighlighted, onTargetMessageHandled, active, sidebar]);
  useEffect(() => {
    if (!highlight) return;
    const timer = window.setTimeout(() => onHighlighted?.(""), 2400);
    return () => window.clearTimeout(timer);
  }, [highlight, onHighlighted]);

  function restoreQuestion(text: string): void {
    if (!text) return;
    setDraft(draft.trim() ? draft + "\n\n" + text : text);
    inputRef.current?.focus();
  }
  function keyDown(event: KeyboardEvent<HTMLTextAreaElement>): void {
    if (composing.current || event.nativeEvent.isComposing || event.keyCode === 229) return;
    if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); void submit(); }
  }
  function submit(): void { if (!media) { scrollToBottom(); void onSubmit(); } }
  const latest = desktop && assistantMode && !externalError
    ? followupMessages.filter((item) => !item.superseded_at && !item.read_at).at(-1) : undefined;
  const lastMessage = messages.at(-1);
  const showProgress = latest && !loading && !busy && (!lastMessage || Date.parse(latest.created_at) > Date.parse(lastMessage.created_at));
  function replyToProgress(id: number, title: string) {
    const narrow = desktop ? window.innerWidth < 1040 : window.matchMedia("(max-width: 640px)").matches;
    onReplyToFollowup?.(id, title);
    if (narrow) closeSidebar();
    requestAnimationFrame(() => { if (narrow) scrollToBottom(); inputRef.current?.focus(); });
  }
  const mediaActions = <>
    <button type="button" title="附件问答" aria-label="附件问答" disabled={mediaDisabled} onClick={() => openMedia([])}>{desktop ? <Paperclip /> : "附件问答"}</button>
    <VoiceInput key={scope(conversationKey || "new")} active={active && !media} disabled={Boolean(mediaDisabled)} onInsert={restoreQuestion} />
  </>;
  return <>
    <header className="workspace-header">{header}
      {assistantMode && desktop && <button type="button" className="desk-progress-toggle" ref={detailsButtonRef}
        onClick={() => sidebar ? closeSidebar() : setSidebar("followups")} aria-expanded={!!sidebar} aria-controls="assistant-sidebar">
        <MessageSquareText />进展{latest && <i aria-label="有未读跟进" />}
      </button>}
      {assistantMode && !desktop && <>
        {onOpenFollowupSettings && <button className="assistant-followup-settings-toggle" type="button" aria-label="跟进设置" title="跟进设置" onClick={onOpenFollowupSettings}>跟进设置</button>}
        <button ref={detailsButtonRef} className="assistant-followups-toggle" type="button" aria-label="事务跟进" title="事务跟进" aria-expanded={sidebar === "followups"} aria-controls="assistant-sidebar" onClick={() => toggleSidebar("followups")}>事务跟进</button>
        <button ref={resultsButtonRef} className="assistant-details-toggle" type="button" aria-label="事务结果" title="事务结果" aria-expanded={sidebar === "results"} aria-controls="assistant-sidebar" onClick={() => toggleSidebar("results")}>事务结果</button>
      </>}
    </header>
    {readingError && <p role="status">{readingError}</p>}
    <section className="conversation" aria-label={assistantMode ? "助理对话内容" : "对话内容"} ref={conversationRef} onScroll={onScroll}>
      {statusMessage && <p className="assistant-entry-status" role={ready ? "status" : "alert"}>{statusMessage}{showRetryEntry && onRetryEntry && <button type="button" onClick={onRetryEntry}>重试加载</button>}</p>}
      {loading ? <p className="empty-note muted">正在读取会话…</p> : <div className="message-column">
        {!messages.length && !activity && !showProgress && <h1 className="welcome-title">{desktop ? (assistantMode ? "今天想安排什么？" : conversationKey ? "还没有消息" : "开始新对话") : assistantMode ? "告诉我想安排什么" : "有什么可以帮你？"}</h1>}
        {messages.map((message) => {
          const actions = message.role === "assistant" && !message.pending && <>
              {message.content && <CopyButton getText={() => message.content} label="复制回答" />}
              {message.content.trim() && (!message.execution || message.execution.stage === "completed") &&
                <ReadAloud rendered key={conversationKey} active={active && !media} text={message.content} />}
              {message.content && <button type="button" title="引用到输入框" aria-label="引用到输入框" onClick={() => restoreQuestion(message.content)}>{desktop ? <Quote /> : "引用到输入框"}</button>}
            </>;
          return <article id={`message-${message.id}`} className={`message message--${message.role} ${highlight === message.id ? "message--highlight" : ""}`} key={`conversation-${message.id}`}>
            <span className="sr-only">{message.role === "user" ? "你" : "dotClaw"}</span>
            <div className="message-body" title={message.created_at}>
              {message.role === "assistant" ? <RunActivityPanel
                message={message} desktopActions={desktop ? actions : undefined}
                activities={(message.run_ids || []).map((id) => activitiesByRunId[id]).filter((activity) => Boolean(activity))}
                canControl={activeMessageId === message.id && !abandoningRunId && !streaming && ["suspended", "recoverable"].includes(phase)}
                abandoningRunId={abandoningRunId}
                onAbandon={(runId) => onAbandon(message.id, runId)}
                onLoadRun={(runId) => onLoadRun(runId)}
                onCheckStatus={(runId) => onCheckStatus(runId)}
                onRestoreInput={() => restoreQuestion(message.execution?.submittedText || "")}
                onApprove={(runId, approved) => onControl(message.id, runId, approved ? "approve" : "reject")}
                onResumeDelegation={(runId) => onControl(message.id, runId, "delegation")}
                onResumeRun={(runId) => onControl(message.id, runId, "resume")}
                assistantPreviewFor={assistantPreviewFor}
                onRetryAssistantPreview={onRetryAssistantPreview}
              >
                <div className="message-content">{!message.content.trim() && (!message.execution || ["completed", "failed", "cancelled"].includes(message.execution.stage)) && !message.pending ? <p className="empty-answer">{message.id.startsWith("local-") ? "本次未获得有效回答" : "该次回答为空"}</p> : <MessageContent content={message.content} />}</div>
              </RunActivityPanel> : <>
                {assistantMode && message.reply_to_notification && <div className="assistant-message-reference">
                  <button type="button" aria-label={`查看跟进：${message.reply_to_notification.title}`} onClick={() => onJumpToFollowup?.(message.reply_to_notification!.notification_id)}>
                    <strong>{message.reply_to_notification.title}</strong><span>{message.reply_to_notification.body}</span>
                  </button>
                </div>}
                <div className="message-content">{message.content}</div>
              </>}
            </div>
            {assistantMode && active && !modalOpen && !sidebar && message.role === "assistant" && !message.pending && !message.background_execution_id &&
              message.run_ids?.flatMap((id) => [
                ...(props.calendarReviews || []).filter((item) => item.run_id === id).map((review) =>
                  <CalendarReviewCard origin="tool" key={review.request_id} review={review} runId={id} />),
                ...suggestions.filter(({ card }) => card.run_id === id).map(({ card, slots }) =>
                  <CalendarReviewCard origin="tool" key={card.request_id} review={card} runId={id} suggestion slots={slots} timezone={slots?.timezone} />),
              ])}
            {!desktop && actions && <div className="message-actions">{actions}</div>}
            {message.role === "assistant" && !message.pending && renderSources?.(message)}
          </article>;
        })}
        {showProgress && <AssistantFollowupMessage inline message={latest} revision={props.followupRevision} onDenied={props.onFollowupDenied}
          onNavigateWork={onNavigateWork} onOpenMessage={onJumpToFollowup} onReply={replyToProgress} onOpenTask={onFocusTask || (() => undefined)} />}
        {creating && <article className="message message--assistant"><div className="execution-status" role="status"><span className="execution-spinner" aria-hidden="true" />正在发送</div></article>}
      </div>}
    </section>
    {assistantMode && active && sidebar && <aside id="assistant-sidebar" className={`assistant-sidebar assistant-sidebar--${sidebar}`} aria-label={sidebar === "results" ? "事务结果" : "事务跟进"}><header>
      {desktop ? <><nav className="desk-progress-tabs" aria-label="助理进展">
        <button type="button" aria-label="事务跟进" aria-pressed={sidebar === "followups"} onClick={() => setSidebar("followups")}><MessageSquareText />跟进</button>
        <button type="button" aria-label="事务结果" aria-pressed={sidebar === "results"} onClick={() => setSidebar("results")}><ListChecks />结果</button>
      </nav>{onOpenFollowupSettings && <button type="button" title="跟进设置" aria-label="跟进设置" onClick={onOpenFollowupSettings}><SlidersHorizontal /></button>}</>
        : <h2>{sidebar === "results" ? "事务结果" : "事务跟进"}</h2>}<button type="button" title="关闭" aria-label="关闭" onClick={() => { closeSidebar(); (!desktop && sidebar === "results" ? resultsButtonRef : detailsButtonRef).current?.focus(); }}>{desktop ? <X /> : "关闭"}</button></header>{sidebar === "results" ? <div className="assistant-details-content"><AssistantResults results={results} errors={resultErrors} loading={resultsLoading} onRetry={onRetryResults || (() => undefined)} onOpenTask={onFocusTask || (() => undefined)} /></div> : <div className="assistant-followups-content">{followupMessages.length === 0 && !externalError && <p className="assistant-followup-empty" role={loadingFollowups ? "status" : "note"}>{loadingFollowups ? "正在读取跟进…" : "暂无事务跟进"}</p>}{followupMessages.slice().sort((a, b) => b.id - a.id).map((message) => <div key={`followup-${message.id}`} className={highlight === `followup-message-${message.id}` ? "message--highlight" : ""}><AssistantFollowupMessage revision={props.followupRevision} onDenied={props.onFollowupDenied} onNavigateWork={onNavigateWork} message={message} onOpenMessage={onJumpToFollowup} onReply={replyToProgress} onOpenTask={onFocusTask || (() => undefined)} /></div>)}{canLoadOlderFollowups && <button className="assistant-followup-older" type="button" disabled={loadingFollowups} onClick={onLoadOlderFollowups}>{loadingFollowups ? "正在读取跟进…" : "加载更早跟进"}</button>}{externalError && <p role="alert">{externalError}</p>}</div>}</aside>}
    <div className="composer-region"
      onPaste={(event) => {
        if (event.clipboardData.files.length) { event.preventDefault(); openMedia(Array.from(event.clipboardData.files)); }
      }}
      onDragOver={(event) => { if (event.dataTransfer.types.includes("Files")) event.preventDefault(); }}
      onDrop={(event) => {
        if (event.dataTransfer.files.length) { event.preventDefault(); openMedia(Array.from(event.dataTransfer.files)); }
      }}>
      {awayFromBottom && <button className="back-to-bottom" type="button" onClick={scrollToBottom}>{hasNewContent ? "有新内容 · 回到底部" : "回到底部"} ↓</button>}
      {(externalError || error) && <div className="error-strip" role="alert"><p>{externalError || error}</p></div>}
      <form className="composer" onSubmit={(event) => { event.preventDefault(); submit(); }}>
        {inputReference}
        {assistantMode && replyReference && <div className="assistant-reply-reference" role="status">
          <span title={replyReference.body}>回复跟进：{replyReference.title}{desktop && <small>{replyReference.body}</small>}</span>
          <button type="button" onClick={onClearReplyReference}>清除</button>
        </div>}
        <label className="sr-only" htmlFor={assistantMode ? "assistant-message-input" : "message-input"}>{assistantMode ? "输入助理消息" : "输入消息"}</label>
        <textarea ref={inputRef} id={assistantMode ? "assistant-message-input" : "message-input"} value={draft} title={desktop ? "Enter 发送，Shift + Enter 换行" : undefined} placeholder={assistantMode ? "描述要处理的事务…" : "输入消息…"} rows={2} disabled={!ready} onChange={(event) => setDraft(event.target.value)} onKeyDown={keyDown} onCompositionStart={() => { composing.current = true; }} onCompositionEnd={() => { composing.current = false; }} />
        {desktop && <div className="desk-composer-tools">{mediaActions}{props.modelPicker}</div>}
        {["running", "stopping"].includes(phase) && (!detached || activity?.status === "running") ? <button className="composer-action" type="button" aria-label="停止运行" disabled={phase === "stopping"} onClick={() => onStop()}>{desktop ? <Square fill="currentColor" /> : "■"}</button> : <button className="composer-action" aria-label="发送消息" type="submit" disabled={!draft.trim() || busy || !ready || creating}>{desktop ? <ArrowUp /> : "↑"}</button>}
      </form>
      <div className="composer-hint">{!desktop && <span>Enter 发送 · Shift + Enter 换行</span>}{!desktop && mediaActions}{extraHint}{storageFailed && <span role="alert">草稿保存失败</span>}</div>
    </div>
    {media && <MediaDialog owner={owner} initialFiles={media.files} model={props.mediaModel}
      createSession={props.createMediaSession} onCreated={(id) => setMedia({ scope: scope(id), files: [] })}
      onClose={() => setMedia(null)} onQuote={(answer) => { setMedia(null); restoreQuestion(answer); }} />}
  </>;
}
