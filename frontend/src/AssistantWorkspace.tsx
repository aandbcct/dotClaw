import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { changeMobileAdmin } from "./MobileDevices";
import { ApiError, getAssistantBatch, getAssistantContactPreferences, getAssistantFollowupMessage, getRuntimeSettings, getWorkspaceOptions, listAssistantFollowupMessages, retryAssistantBatch, retryAssistantTurnIndex, updateAssistantContactPreferences } from "./api";
import { BackgroundExecutionDialog } from "./BackgroundExecutionControls";
import { ConversationPanel } from "./ConversationPanel";
import { followupTitle } from "./AssistantFollowupMessage";
import { AssistantHistory } from "./AssistantHistory";
import { Dialog } from "./Dialog";
import { ChevronDown, History } from "lucide-react";
import { desktopConnected, displayModel, scopedKey } from "./desktop/transport";
import { SearchSources } from "./SearchSources";
import { useDraft } from "./useDraft";
import { useAssistantReading } from "./useAssistantReading";
import { WorkProgress } from "./WorkProgress";
import { useCalendarReviews } from "./useCalendarReviews";
import { useAssistantResults } from "./useAssistantResults";
import { useAssistantWorkspace } from "./useAssistantWorkspace";
import type { WorkTarget, AssistantWorkRef, FollowupContactPreferences, FollowupMessage, FollowupPreferencesRequest } from "./types";
import "./assistant-workspace.css";

/** 阅读与草稿以已确认话题或当前交谈段为界。 */
export function AssistantWorkspace({ desktopMode, wakeRevision, locateNotificationId, onLocated, onNavigateWork, controlExecutionId, onControlExecution, active: enabled, theme, onToggleTheme, onOpenNavigation, onFocusTask, onOpenWork, onOperationsCommitted, notificationRevision = 0, targetNotificationId, onTargetNotificationHandled }: {
  desktopMode?: "local" | "external";
  wakeRevision?: number; locateNotificationId?: number | null; onLocated?: () => void;
  onNavigateWork?: (ref: WorkTarget) => void;
  controlExecutionId?: string | null; onControlExecution?: (id: string | null) => void;
  active: boolean; theme: "light" | "dark"; onToggleTheme: () => void; onOpenNavigation: () => void;
  onFocusTask: (taskId: string) => void; onOpenWork: (ref: AssistantWorkRef) => void; onOperationsCommitted: () => void;
  notificationRevision?: number; targetNotificationId?: number | null; onTargetNotificationHandled?: () => void;
}) {
  const desktop = desktopConnected();
  const workspace = useAssistantWorkspace(enabled);
  const [restore, setRestore] = useState(0);
  const episode = workspace.state?.current_episode?.id;
  const selectionKey = scopedKey("dotclaw.reading.selected.personal");
  const [topicError, setTopicError] = useState("");
  const [selectedTopic, setSelectedTopic] = useState<string | null>(null);
  useLayoutEffect(() => {
    try { setSelectedTopic(localStorage.getItem(selectionKey)); }
    catch { setTopicError("无法读取上次选择的话题"); }
  }, [selectionKey]);
  function selectTopic(value: string | null) {
    setSelectedTopic(value);
    try {
      if (value) localStorage.setItem(selectionKey, value);
      else localStorage.removeItem(selectionKey);
      setTopicError("");
    } catch { setTopicError("话题选择未保存，请保持页面打开"); }
  }
  const topic = selectedTopic || workspace.state?.focus?.topic_id;
  const readingId = !workspace.state ? null : "assistant:personal:" + (topic ? "topic:" + topic : "episode:" + (episode || "new"));
  const previous = !selectedTopic ? workspace.state?.focus?.unique_episode_id : undefined;
  const migrateFrom = previous ? "assistant:personal:episode:" + previous : undefined;
  const { draft, setDraft, storageFailed, legacy } = useDraft(readingId || "assistant:personal:loading", migrateFrom);
  const reading = useAssistantReading(readingId, enabled, restore, migrateFrom, selectedTopic);
  const { reference: continueReference, setReference: setContinueReference, reply: replyReference, setReply: setReplyReference } = reading;
  const [historyOpen, setHistoryOpen] = useState(false);
  const [historyTopic, setHistoryTopic] = useState<string | undefined>();
  const [models, setModels] = useState<string[] | null>(null);
  const [modelError, setModelError] = useState("");
  const [modelBusy, setModelBusy] = useState(false);
  const [organizerError, setOrganizerError] = useState("");
  const [organizerMessage, setOrganizerMessage] = useState("");
  const [retrying, setRetrying] = useState<string | null>(null);
  const [followupMessages, setFollowupMessages] = useState<FollowupMessage[]>([]);
  const followupMessagesRef = useRef(followupMessages);
  followupMessagesRef.current = followupMessages;
  const [followupBefore, setFollowupBefore] = useState<number | null>(null);
  const followupMaxId = useRef(0);
  const followupBeforeRef = useRef<number | null>(null);
  const followupHistoryLoaded = useRef(false);
  const [followupLoading, setFollowupLoading] = useState(false);
  const [followupError, setFollowupError] = useState("");
  const followupTargetRequest = useRef(0);
  const viewedFollowup = useRef<number | null>(null);
  const [targetMessage, setTargetMessage] = useState<string | null>(null);
  const [targetMessageRevision, setTargetMessageRevision] = useState(0);
  const [preferencesOpen, setPreferencesOpen] = useState(false);
  function discardDenied(id: number, reason: unknown) {
    if (!(reason instanceof ApiError && reason.status === 403)) return;
    setFollowupMessages((items) => items.filter((item) => item.id !== id));
    setReplyReference((current) => current?.notificationId === id ? null : current);
  }
  useEffect(() => {
    if (!replyReference) return;
    const message = followupMessages.find((item) => item.id === replyReference.notificationId);
    if (message?.can_reply && message.body !== replyReference.body) {
      setReplyReference({ notificationId: message.id, title: followupTitle(message), body: message.body });
    }
    if (message?.can_reply === false) {
      setReplyReference(null);
      setFollowupError("这条消息已不可引用，请核对后再发送。");
    }
  }, [followupMessages, replyReference]);
  useEffect(() => {
    const refresh = () => { followupTargetRequest.current++; setRestore((value) => value + 1); };
    window.addEventListener("dotclaw:source-change", refresh);
      window.addEventListener("focus", refresh);
    window.addEventListener("online", refresh);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      window.removeEventListener("dotclaw:source-change", refresh);
      window.removeEventListener("focus", refresh);
      window.removeEventListener("online", refresh);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, []);
  useLayoutEffect(() => {
    let current = true;
    setFollowupMessages([]);
    setReplyReference((item) => item && { ...item, title: "正在核实引用", body: "" });
    followupHistoryLoaded.current = false;
    if (document.visibilityState === "hidden") return;
    setFollowupLoading(true);
    void listAssistantFollowupMessages({ limit: 50 }).then((page) => {
      if (!current) return;
      setFollowupMessages((existing) => [...new Map([...existing, ...page.items].map((item) => [item.id, item])).values()].sort((a, b) => a.id - b.id));
      followupMaxId.current = Math.max(followupMaxId.current, ...page.items.map((item) => item.id));
      if (!followupHistoryLoaded.current) {
        followupHistoryLoaded.current = true;
        followupBeforeRef.current = page.next_before_id;
        setFollowupBefore(page.next_before_id);
      }
      setFollowupError("");
    }).catch((error) => { if (current) setFollowupError(error instanceof Error ? error.message : "读取跟进消息失败"); })
      .finally(() => { if (current) setFollowupLoading(false); });
    return () => { current = false; };
  }, [enabled, restore, wakeRevision]);

  useLayoutEffect(() => {
    if (!notificationRevision) return;
    setFollowupMessages((items) => items.filter((item) => item.strategy !== "awareness"));
    let current = true;
    void (async () => {
      try {
        const previousAfter = followupMaxId.current;
        const latest = await listAssistantFollowupMessages({ limit: 50 });
        if (!current) return;
        setFollowupMessages((existing) => [...new Map([...existing, ...latest.items].map((item) => [item.id, item])).values()].sort((a, b) => a.id - b.id));
        if (!followupHistoryLoaded.current) {
          followupHistoryLoaded.current = true;
          followupBeforeRef.current = latest.next_before_id;
          setFollowupBefore(latest.next_before_id);
        }
        let after = previousAfter || latest.items.reduce((max, item) => Math.max(max, item.id), 0);
        let more = true;
        while (current && more) {
          const page = await listAssistantFollowupMessages({ after_id: after, limit: 50 });
          if (!current) return;
          setFollowupMessages((existing) => [...new Map([...existing, ...page.items].map((item) => [item.id, item])).values()].sort((a, b) => a.id - b.id));
          after = page.items.reduce((max, item) => Math.max(max, item.id), after);
          followupMaxId.current = Math.max(followupMaxId.current, after);
          more = page.items.length === 50 && after > 0;
        }
        // 从历史深链打开的消息可能不在最近一页，仍须刷新其权限和取代状态。
        const focused = viewedFollowup.current;
        if (focused && followupMessagesRef.current.some((message) => message.id === focused)
            && !latest.items.some((message) => message.id === focused)) {
          const selected = await getAssistantFollowupMessage(focused).catch((reason) => {
            if (current) discardDenied(focused, reason);
            throw reason;
          });
          if (!current) return;
          if (viewedFollowup.current === focused) {
            setFollowupMessages((items) => items.map((old) => old.id === focused ? selected : old));
          }
        }
      } catch (error) { if (current) setFollowupError(error instanceof Error ? error.message : "同步跟进消息失败"); }
    })();
    return () => { current = false; };
  }, [notificationRevision, enabled, restore, wakeRevision]);

  useEffect(() => {
    if (!targetNotificationId) return;
    let current = true;
    const id = targetNotificationId;
    viewedFollowup.current = id;
    const version = ++followupTargetRequest.current;
    setReplyReference(null);
    setTargetMessage(`followup-message-${id}`);
    setTargetMessageRevision((revision) => revision + 1);
    const loaded = followupMessagesRef.current.find((item) => item.id === id);
    void (loaded && loaded.can_reply === undefined ? Promise.resolve(loaded) : getAssistantFollowupMessage(id)).then((item) => {
      if (!current || version !== followupTargetRequest.current) return;
      setFollowupMessages((existing) => [...new Map([...existing, item].map((entry) => [entry.id, entry])).values()].sort((a, b) => a.id - b.id));
      if (item.can_reply ?? item.task_refs.length > 0) {
        setReplyReference({ notificationId: item.id, title: followupTitle(item), body: item.body });
        setFollowupError("");
      } else {
        setReplyReference(null);
        setFollowupError("这条消息当前不可引用。");
      }
    }).catch((error) => {
      if (!current || version !== followupTargetRequest.current) return;
      discardDenied(id, error);
      setFollowupError(error instanceof ApiError && error.status === 404 ? "这条跟进已删除或不可用。" : error instanceof Error ? error.message : "无法读取目标跟进");
      setTargetMessage(null);
    })
      .finally(() => { if (current) onTargetNotificationHandled?.(); });
    return () => { current = false; };
  }, [targetNotificationId]);

  async function loadOlderFollowups() {
    if (followupBeforeRef.current === null || followupLoading) return;
    setFollowupLoading(true);
    try {
      const page = await listAssistantFollowupMessages({ before_id: followupBeforeRef.current, limit: 50 });
      setFollowupMessages((existing) => [...new Map([...page.items, ...existing].map((item) => [item.id, item])).values()].sort((a, b) => a.id - b.id));
      followupBeforeRef.current = page.next_before_id;
      followupHistoryLoaded.current = true;
      setFollowupBefore(page.next_before_id);
      setFollowupError("");
    } catch (error) { setFollowupError(error instanceof Error ? error.message : "读取更早跟进失败"); }
    finally { setFollowupLoading(false); }
  }

  // 系统通知仅定位原文，不替换输入框中的回复对象或续聊引用。
  useEffect(() => {
    if (!locateNotificationId) return;
    void jumpToFollowup(locateNotificationId);
    onLocated?.();
  }, [locateNotificationId]);

  async function jumpToFollowup(notificationId: number) {
    viewedFollowup.current = notificationId;
    const version = ++followupTargetRequest.current;
    setTargetMessage(`followup-message-${notificationId}`);
    setTargetMessageRevision((revision) => revision + 1);
    setFollowupError("");
    if (followupMessagesRef.current.some((item) => item.id === notificationId && item.can_reply === undefined)) return;
    setFollowupError("正在读取这条跟进…");
    try {
      const item = await getAssistantFollowupMessage(notificationId);
      if (version !== followupTargetRequest.current) return;
      setFollowupMessages((existing) => [...new Map([...existing, item].map((entry) => [entry.id, entry])).values()].sort((a, b) => a.id - b.id));
      setFollowupError("");
    } catch (error) {
      if (version !== followupTargetRequest.current) return;
      discardDenied(notificationId, error);
      setFollowupError(error instanceof ApiError && error.status === 404 ? "这条跟进已删除或不可用。" : error instanceof Error ? error.message : "无法读取目标跟进");
      setTargetMessage(null);
    }
  }

  const runIds = Array.from(new Set(workspace.messages.flatMap((message) => message.run_ids || [])));
  const results = useAssistantResults(runIds, workspace.activities, onOperationsCommitted);
  const calendar = useCalendarReviews(enabled, workspace.messages, results.results);
  useEffect(() => {
    try { localStorage.removeItem("dotclaw.last-assistant-session.v1"); } catch { /* 本地偏好不可用不影响服务端入口。 */ }
  }, []);
  async function send(): Promise<void> {
    const content = draft.trim();
    if (!content || workspace.busy || targetNotificationId || !reading.ready) return;
    const reply = replyReference; const reference = continueReference;
    await workspace.send(content, reply?.notificationId, reference?.target, () => {
      if (selectedTopic) selectTopic(null);
      setDraft(""); setReplyReference((current) => current === reply ? null : current); setContinueReference((current) => current === reference ? null : current);
    });
  }
  async function retryPending(): Promise<void> {
    const request = workspace.pending;
    if (!request) return;
    await workspace.retry(() => {
      if (draft.trim() === request.content) setDraft("");
      if (request.reply_to_notification_id !== undefined) setReplyReference((current) => current?.notificationId === request.reply_to_notification_id ? null : current);
      const reference = request.continue_ref;
      if (reference) setContinueReference((current) => current && current.target.kind === reference.kind && current.target.id === reference.id ? null : current);
    });
  }
  async function changeModel(model: string): Promise<void> {
    setModelBusy(true); setModelError("");
    try { await workspace.setModel(model); setModels(null); } catch (failure) { setModelError(failure instanceof Error ? failure.message : "切换模型失败"); } finally { setModelBusy(false); }
  }
  async function retryHistory(id: string, kind: "batch" | "turn"): Promise<void> {
    setRetrying(id); setOrganizerError(""); setOrganizerMessage("");
    try {
      if (kind === "batch") { const result = await retryAssistantBatch(id); setOrganizerMessage(`整理批次：${result.state}${result.error_message ? " · " + result.error_message : ""}`); }
      else { await retryAssistantTurnIndex(id); setOrganizerMessage("原文索引已重试，不会重新执行用户工作"); }
      await workspace.refresh();
    } catch (failure) { setOrganizerError(failure instanceof Error ? failure.message : "重试失败"); } finally { setRetrying(null); }
  }
  async function inspectBatch(id: string): Promise<void> {
    setOrganizerError("");
    try { const value = await getAssistantBatch(id); setOrganizerMessage(`整理批次 ${value.id} · ${value.state} · 第 ${value.attempt} 次${value.error_message ? " · " + value.error_message : ""}`); }
    catch (failure) { setOrganizerError(failure instanceof Error ? failure.message : "读取整理状态失败"); }
  }
  const failedMobile = desktopMode !== "external" && workspace.state?.active_turn?.can_retry_mobile ? workspace.state.active_turn : null;
  const savedInput = failedMobile && workspace.messages.find((message) => message.id === failedMobile.user_message_id);
  const savedTarget = failedMobile?.mobile_continue;
  async function continueMobile() {
    if (!failedMobile || !savedInput) return;
    setRetrying(failedMobile.id);
    setOrganizerError("");
    try {
      await changeMobileAdmin("/turns/" + encodeURIComponent(failedMobile.id) + "/retry-prepare", "POST", { run_id: failedMobile.run_id });
    } catch (reason) {
      setOrganizerError(reason instanceof Error ? reason.message : "请核对原请求的运行状态");
    } finally {
      await workspace.refresh();
      setRetrying(null);
    }
  }
  const picker = <div className="model-context"><button className="model-selector" type="button" disabled={workspace.busy || modelBusy} onClick={() => { setModelError(""); void getWorkspaceOptions().then((value) => setModels(value.models)).catch((failure) => setModelError(failure instanceof Error ? failure.message : "模型读取失败")); }}><span>{displayModel(workspace.state?.model_id || "选择模型")}</span> {desktop ? <ChevronDown /> : "⌄"}</button>{modelError && !models && <span role="alert">{modelError}</span>}</div>;
  const organizing = workspace.state?.organizing;
  const batchIds = Array.from(new Set([...(organizing?.failed_batch_ids || []), ...(organizing?.blocked_batch_id ? [organizing.blocked_batch_id] : [])]));
  return <>
    <ConversationPanel modelPicker={desktop && picker} wakeRevision={wakeRevision} onNavigateWork={onNavigateWork} assistantMode modalOpen={Boolean(controlExecutionId) || Boolean(models) || preferencesOpen || historyOpen} active={enabled} ready={Boolean(workspace.state) && !workspace.pending && !targetNotificationId}
      messages={workspace.messages} phase={workspace.phase} activity={workspace.activity} activitiesByRunId={workspace.activities}
      activeMessageId={workspace.activeMessageId} abandoningRunId={workspace.abandoningRunId} loading={workspace.loading}
      error={workspace.error} detached={workspace.detached} busy={workspace.busy} streaming={workspace.streaming}
      conversationKey={readingId || undefined} draft={draft} setDraft={setDraft} storageFailed={storageFailed}
      onSubmit={send} onStop={() => void workspace.stop()} onControl={(_messageId, runId, action) => void workspace.control(runId, action)}
      onLoadRun={(runId) => void workspace.loadRun(runId)} onCheckStatus={(runId) => { const target = runId || workspace.activeRunId; if (target) void workspace.loadRun(target); }} onAbandon={(_messageId, runId) => void workspace.abandon(runId)}
      statusMessage={workspace.loading ? "正在读取助理…" : !workspace.state ? workspace.error : ""} showRetryEntry={Boolean(workspace.error)} onRetryEntry={() => void workspace.refresh()}
      header={<>
        {!desktop && <button className="menu-button" type="button" aria-label="打开会话列表" onClick={onOpenNavigation}>☰</button>}
        {!desktop && picker}
        <span className="header-title">{desktop ? "个人助理" : workspace.state?.current_episode?.title || "个人助理"}</span>
        <button type="button" title="历史" aria-label="历史" onClick={() => { setHistoryTopic(undefined); setHistoryOpen(true); }}>{desktop && <History />}历史</button>
        {!desktop && <button className="icon-button theme-button" type="button" aria-label={theme === "light" ? "切换深色外观" : "切换浅色外观"} onClick={onToggleTheme}>{theme === "light" ? "☾" : "☀"}</button>}
      </>}
      inputReference={<>
        {failedMobile && savedInput && <div className="assistant-pending-request" role="status">
          <span>手机请求已保存，运行准备失败 · {new Date(failedMobile.accepted_at).toLocaleString()}<br />{savedInput.content}</span>
          {savedTarget && <span>接续的{({ turn: "轮次", episode: "对话", topic: "话题" })[savedTarget.kind]} · {savedTarget.at && new Date(savedTarget.at).toLocaleString()}<br />
            {savedTarget.label ?? "原引用已不可查看"} <small>（{savedTarget.id}）</small></span>}
          {savedInput.reply_to_notification && <span>回复汇报 #{savedInput.reply_to_notification.notification_id} · {savedInput.reply_to_notification.title}<br />
            {savedInput.reply_to_notification.body}</span>}
          <button type="button" disabled={retrying !== null} onClick={() => void continueMobile()}>继续这次请求</button>
        </div>}
        {workspace.pending && <div className="assistant-pending-request" role="status"><span>{workspace.streaming ? "正在发送" : "发送结果待确认"}：{workspace.pending.content}</span><button type="button" disabled={workspace.streaming} onClick={() => void retryPending()}>按原请求重试</button><button type="button" onClick={() => void workspace.refresh()}>查询当前状态</button></div>}
        {continueReference && <div className="assistant-reply-reference" role="status"><span>继续：{continueReference.title}</span><button type="button" onClick={() => { selectTopic(null); setContinueReference(null); }}>清除引用</button></div>}
      </>}
      mediaModel={workspace.state?.model_id} mediaDisabled={modelBusy}
      extraHint={<>
        {topicError && <span role="alert">{topicError}</span>}
        {reading.error && <span role="alert">{reading.error}</span>}
        {legacy && !draft && <button type="button" onClick={() => setDraft(legacy)}>取用旧草稿</button>}
        {calendar.error && <span role="alert">无法读取待确认日程 · {calendar.error} <button type="button" onClick={calendar.retry}>重试读取</button></span>}
        {workspace.before && <button type="button" onClick={() => void workspace.older()}>加载本段更早原文</button>}
        {workspace.state?.focus && <button type="button" onClick={() => { setHistoryTopic(workspace.state!.focus!.topic_id); setHistoryOpen(true); }}>当前话题：{workspace.state.focus.title}</button>}
        {organizing && (organizing.pending > 0 || organizing.running_batch_id || organizing.failed > 0 || organizing.index_failed_count > 0) && <span className="history-organization-status">待整理 {organizing.pending} · 整理失败 {organizing.failed} · 原文索引失败 {organizing.index_failed_count}</span>}
        {organizing?.running_batch_id && <button type="button" onClick={() => void inspectBatch(organizing.running_batch_id!)}>查看整理状态</button>}
        {batchIds.map((id) => <span key={id}><button type="button" onClick={() => void inspectBatch(id)}>查看整理错误</button><button type="button" disabled={retrying !== null} onClick={() => void retryHistory(id, "batch")}>重试整理</button></span>)}
        {organizing?.index_failed_turn_ids.map((id) => <button key={id} type="button" disabled={retrying !== null} onClick={() => void retryHistory(id, "turn")}>重试原文索引</button>)}
        {organizing?.blocked_reason && <span role="status">{organizing.blocked_reason}</span>}
        {organizerError && <span role="alert">{organizerError}</span>}{organizerMessage && <span role="status">{organizerMessage}</span>}
      </>}
      calendarReviews={calendar.reviews}
      onFocusTask={onFocusTask} results={results.results} resultErrors={results.errors} resultsLoading={results.loading} onRetryResults={(runId) => void results.refreshRun(runId)} assistantPreviewFor={results.previewFor} onRetryAssistantPreview={results.retryPreview}
      renderSources={(message) => <>
        {message.related_work?.length && enabled ? <details className="work-progress-list"
          open={reading.expanded.includes(message.id)} onToggle={event => {
            const open = event.currentTarget.open;
            reading.setExpanded(items => open === items.includes(message.id) ? items : open ? [...items, message.id] : items.filter(id => id !== message.id));
          }}>
          <summary>查看进度 · {message.related_work.length} 项</summary>
          {reading.expanded.includes(message.id) && message.related_work.map(item =>
            <WorkProgress key={item.kind + item.target} item={item} onDetail={item.kind === "job"
              ? () => onOpenWork({ kind: "background_job", entity_id: item.target }) : undefined} />)}
        </details> : null}
        {message.background_execution_id && <button className="background-receipt-link" type="button" onClick={() => onControlExecution?.(message.background_execution_id!)}>查看并处理后台执行</button>}
        {message.run_ids?.length ? <SearchSources sessionId={null} runIds={message.run_ids} /> : null}
      </>}
      followupRevision={notificationRevision} onFollowupDenied={(id, reason) => {
        discardDenied(id, reason);
        setFollowupError(reason.message);
      }}
      followupMessages={followupMessages} replyReference={replyReference} targetMessage={targetMessage} targetMessageRevision={targetMessageRevision} onTargetMessageHandled={() => setTargetMessage(null)}
      onReplyToFollowup={(notificationId, title) => {
        followupTargetRequest.current += 1;
        viewedFollowup.current = notificationId;
        const message = followupMessages.find((item) => item.id === notificationId);
        if (message) setReplyReference({ notificationId, title, body: message.body });
      }}
      onJumpToFollowup={(notificationId) => void jumpToFollowup(notificationId)} onClearReplyReference={() => setReplyReference(null)} onOpenFollowupSettings={() => setPreferencesOpen(true)} onLoadOlderFollowups={() => void loadOlderFollowups()} canLoadOlderFollowups={followupBefore !== null} loadingFollowups={followupLoading} externalError={followupError}
    />
    {enabled && controlExecutionId && <BackgroundExecutionDialog key={controlExecutionId} executionId={controlExecutionId} onClose={() => onControlExecution?.(null)} />}
    {historyOpen && <AssistantHistory initialTopicId={historyTopic} onClose={() => setHistoryOpen(false)} onContinue={(target, title) => {
      if (target.kind === "topic" && target.id !== selectedTopic) selectTopic(target.id);
      else setContinueReference({ target, title });
    }} onOpenWork={(ref) => { setHistoryOpen(false); onOpenWork(ref); }} />}
    {models && <Dialog title="选择助理模型" onClose={() => setModels(null)}><p className="muted">用于后续消息，当前运行保持原模型。</p><div className="menu-actions">{models.map((model) => <button key={model} type="button" disabled={modelBusy} aria-pressed={workspace.state?.model_id === model} onClick={() => void changeModel(model)}>{displayModel(model)}</button>)}</div>{modelError && <p role="alert">{modelError}</p>}</Dialog>}
    {preferencesOpen && <FollowupPreferencesDialog onClose={() => setPreferencesOpen(false)} />}
  </>;
}

function FollowupPreferencesDialog({ onClose }: { onClose: () => void }) {
  const [preferences, setPreferences] = useState<FollowupContactPreferences | null>(null);
  const [schedulerEnabled, setSchedulerEnabled] = useState<boolean | null>(null);
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [pending, setPending] = useState<FollowupPreferencesRequest | null>(null);
  async function reload() {
    setLoading(true); setError("");
    try {
      const [response, settings] = await Promise.all([getAssistantContactPreferences(), getRuntimeSettings()]);
      setPreferences(response.preferences); setStart(response.preferences.window_start); setEnd(response.preferences.window_end);
      setSchedulerEnabled(settings.general.scheduler_enabled); setPending(null);
    } catch (reason) { setError(reason instanceof Error ? reason.message : "读取联系窗口失败"); }
    finally { setLoading(false); }
  }
  useEffect(() => { void reload(); }, []);
  async function save(request: FollowupPreferencesRequest) {
    setBusy(true); setError("");
    try {
      const result = await updateAssistantContactPreferences(request);
      if (result.outcome === "failed") { setError(result.error?.code === "version_conflict" ? "联系窗口版本冲突" : result.error?.message || "更新联系窗口失败"); setPending(null); return; }
      await reload();
    } catch (reason) {
      setError(reason instanceof ApiError && reason.status === 409 ? "联系窗口版本冲突" : reason instanceof Error ? reason.message : "保存结果待确认");
      if (reason instanceof ApiError && reason.status >= 400 && reason.status < 500) setPending(null);
      else setPending(request);
    } finally { setBusy(false); }
  }
  return <Dialog title="跟进联系窗口" onClose={onClose}>
    {schedulerEnabled === false && <p className="followup-preferences__note" role="status">调度器已关闭。联系窗口仍可读取和修改，但后台检查暂不会运行。</p>}
    {loading ? <p role="status">正在读取设置…</p> : <form className="followup-preferences__form" onSubmit={(event) => {
      event.preventDefault();
      if (!preferences || pending) return;
      const request: FollowupPreferencesRequest = { window_start: start, window_end: end, expected_version: preferences.version, request_id: crypto.randomUUID() };
      void save(request);
    }}>
      <label>联系窗口开始<input type="time" required value={start} onChange={(event) => setStart(event.target.value)} disabled={busy || pending !== null} /></label>
      <label>联系窗口结束<input type="time" required value={end} onChange={(event) => setEnd(event.target.value)} disabled={busy || pending !== null} /></label>
      <button type="submit" disabled={!preferences || busy || pending !== null}>保存</button>
      {pending && <button type="button" disabled={busy} onClick={() => void save(pending)}>{busy ? "正在重试…" : "按原请求重试"}</button>}
    </form>}
    {error && <p role="alert">{error}{error.includes("冲突") || error.includes("已变化") ? " 请刷新最新值。" : ""}</p>}
    {(error.includes("冲突") || error.includes("已变化")) && <button type="button" disabled={busy} onClick={() => void reload()}>刷新最新设置</button>}
    <footer><button type="button" onClick={onClose}>关闭</button></footer>
  </Dialog>;
}
