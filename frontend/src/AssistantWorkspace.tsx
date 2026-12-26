import { useEffect, useRef, useState } from "react";
import { ApiError, checkAssistantScreenshot, getAssistantBatch, getAssistantContactPreferences, getAssistantFollowupMessage, getRuntimeSettings, getWorkspaceOptions, listAssistantFollowupMessages, retryAssistantBatch, retryAssistantTurnIndex, updateAssistantContactPreferences } from "./api";
import { BackgroundExecutionDialog } from "./BackgroundExecutionControls";
import { ConversationPanel } from "./ConversationPanel";
import { followupTitle } from "./AssistantFollowupMessage";
import { AssistantHistory } from "./AssistantHistory";
import { Dialog } from "./Dialog";
import { SearchSources } from "./SearchSources";
import { useDraft } from "./useDraft";
import { useAssistantResults } from "./useAssistantResults";
import { useAssistantWorkspace } from "./useAssistantWorkspace";
import type { WorkTarget, AssistantHistoryTarget, AssistantWorkRef, FollowupContactPreferences, FollowupMessage, FollowupPreferencesRequest } from "./types";
import "./assistant-workspace.css";

/** 助理入口持续观察运行，交谈段变化不会切换草稿归属。 */
export function AssistantWorkspace({ onNavigateWork, controlExecutionId, onControlExecution, active: enabled, theme, onToggleTheme, onOpenNavigation, onFocusTask, onOpenWork, onOperationsCommitted, notificationRevision = 0, targetNotificationId, onTargetNotificationHandled }: {
  onNavigateWork?: (ref: WorkTarget) => void;
  controlExecutionId?: string | null; onControlExecution?: (id: string | null) => void;
  active: boolean; theme: "light" | "dark"; onToggleTheme: () => void; onOpenNavigation: () => void;
  onFocusTask: (taskId: string) => void; onOpenWork: (ref: AssistantWorkRef) => void; onOperationsCommitted: () => void;
  notificationRevision?: number; targetNotificationId?: number | null; onTargetNotificationHandled?: () => void;
}) {
  const workspace = useAssistantWorkspace(enabled);
  const { draft, setDraft, storageFailed } = useDraft("assistant:personal");
  const [historyOpen, setHistoryOpen] = useState(false);
  const [historyTopic, setHistoryTopic] = useState<string | undefined>();
  const [continueReference, setContinueReference] = useState<{ target: AssistantHistoryTarget; title: string } | null>(null);
  const [models, setModels] = useState<string[] | null>(null);
  const [modelError, setModelError] = useState("");
  const [modelBusy, setModelBusy] = useState(false);
  const screenshotInput = useRef<HTMLInputElement>(null);
  const screenshotModel = useRef("");
  const [checking, setChecking] = useState(false);
  const [screenshot, setScreenshot] = useState("");
  const [screenshotError, setScreenshotError] = useState("");
  const screenshotDisabled = checking || modelBusy || !workspace.state || workspace.busy || Boolean(workspace.pending || targetNotificationId);

  function clearScreenshot() {
    setScreenshot("");
    setScreenshotError("");
  }

  async function checkImage(files: File[], expectedModel: string) {
    if (!files.length || screenshotDisabled) return;
    clearScreenshot();
    const file = files[0];
    if (files.length !== 1 || !["image/png", "image/jpeg"].includes(file.type) || !file.size) {
      setScreenshotError("请选择一张非空 PNG 或 JPEG 截图。");
      return;
    }
    if (file.size > 5 * 1024 * 1024) {
      setScreenshotError("截图不能超过 5 MiB。");
      return;
    }
    setChecking(true);
    try {
      const signature = file.type === "image/png" ? [137, 80, 78, 71, 13, 10, 26, 10] : [255, 216, 255];
      const head = new Uint8Array(await file.slice(0, signature.length).arrayBuffer());
      if (!signature.every((byte, index) => head[index] === byte)) {
        setScreenshotError("文件头与图片类型不符，请重新选择截图。");
        return;
      }
      const result = await checkAssistantScreenshot(file, expectedModel);
      setScreenshot(result.text);
    } catch (error) {
      setScreenshotError(error instanceof ApiError ? error.message : "无法读取或发送截图，请重试。");
    } finally {
      setChecking(false);
    }
  }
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
  const [replyReference, setReplyReference] = useState<{ notificationId: number; title: string; body: string } | null>(null);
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
    if (message?.can_reply === false) {
      setReplyReference(null);
      setFollowupError("这条消息已不可引用，请核对后再发送。");
    }
  }, [followupMessages, replyReference]);
  useEffect(() => {
    let current = true;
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
  }, []);

  useEffect(() => {
    if (!notificationRevision) return;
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
  }, [notificationRevision]);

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
  useEffect(() => {
    try { localStorage.removeItem("dotclaw.last-assistant-session.v1"); } catch { /* 本地偏好不可用不影响服务端入口。 */ }
  }, []);
  async function send(): Promise<void> {
    const content = draft.trim();
    if (!content || checking || workspace.busy || targetNotificationId) return;
    const reply = replyReference; const reference = continueReference;
    await workspace.send(content, reply?.notificationId, reference?.target, () => {
      clearScreenshot();
      setDraft(""); setReplyReference((current) => current === reply ? null : current); setContinueReference((current) => current === reference ? null : current);
    });
  }
  async function retryPending(): Promise<void> {
    const request = workspace.pending;
    if (!request) return;
    await workspace.retry(() => {
      clearScreenshot();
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
  const organizing = workspace.state?.organizing;
  const batchIds = Array.from(new Set([...(organizing?.failed_batch_ids || []), ...(organizing?.blocked_batch_id ? [organizing.blocked_batch_id] : [])]));
  return <>
    <ConversationPanel onNavigateWork={onNavigateWork} assistantMode modalOpen={Boolean(controlExecutionId) || Boolean(models) || preferencesOpen || historyOpen} active={enabled} ready={Boolean(workspace.state) && !workspace.pending && !targetNotificationId}
      messages={workspace.messages} phase={workspace.phase} activity={workspace.activity} activitiesByRunId={workspace.activities}
      activeMessageId={workspace.activeMessageId} abandoningRunId={workspace.abandoningRunId} loading={workspace.loading}
      error={workspace.error} detached={workspace.detached} busy={workspace.busy || checking} streaming={workspace.streaming}
      conversationKey={workspace.state?.current_episode?.id} draft={draft} setDraft={setDraft} storageFailed={storageFailed}
      onSubmit={send} onStop={() => void workspace.stop()} onControl={(_messageId, runId, action) => void workspace.control(runId, action)}
      onLoadRun={(runId) => void workspace.loadRun(runId)} onCheckStatus={(runId) => { const target = runId || workspace.activeRunId; if (target) void workspace.loadRun(target); }} onAbandon={(_messageId, runId) => void workspace.abandon(runId)}
      statusMessage={workspace.loading ? "正在读取助理…" : !workspace.state ? workspace.error : ""} showRetryEntry={Boolean(workspace.error)} onRetryEntry={() => void workspace.refresh()}
      header={<>
        <button className="menu-button" type="button" aria-label="打开会话列表" onClick={onOpenNavigation}>☰</button>
        <div className="model-context"><button className="model-selector" type="button" disabled={workspace.busy || modelBusy || checking} onClick={() => { setModelError(""); void getWorkspaceOptions().then((value) => setModels(value.models)).catch((failure) => setModelError(failure instanceof Error ? failure.message : "模型读取失败")); }}>{workspace.state?.model_id || "选择模型"} ⌄</button>{modelError && !models && <span role="alert">{modelError}</span>}</div>
        <span className="header-title">{workspace.state?.current_episode?.title || "个人助理"}</span>
        <button type="button" onClick={() => { setHistoryTopic(undefined); setHistoryOpen(true); }}>历史</button>
        <button className="icon-button theme-button" type="button" aria-label={theme === "light" ? "切换深色外观" : "切换浅色外观"} onClick={onToggleTheme}>{theme === "light" ? "☾" : "☀"}</button>
      </>}
      inputReference={<>
        {workspace.pending && <div className="assistant-pending-request" role="status"><span>{workspace.streaming ? "正在发送" : "发送结果待确认"}：{workspace.pending.content}</span><button type="button" disabled={workspace.streaming} onClick={() => void retryPending()}>按原请求重试</button><button type="button" onClick={() => void workspace.refresh()}>查询当前状态</button></div>}
        {continueReference && <div className="assistant-reply-reference" role="status"><span>继续：{continueReference.title}</span><button type="button" onClick={() => setContinueReference(null)}>清除引用</button></div>}
      </>}
      screenshotResult={(checking || screenshot || screenshotError) && <article className="message message--assistant">
        <div className="message-body" role={screenshotError ? "alert" : "status"}>
          <strong>截图核对 · 只读，不保存到对话</strong>
          <div style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{checking ? "正在核对时间与事项…" : screenshotError || screenshot}</div>
          {!checking && <button type="button" onClick={clearScreenshot}>关闭核对结果</button>}
        </div>
      </article>}
      extraHint={<>
        <input hidden type="file" aria-label="选择核对截图" ref={screenshotInput} accept="image/png,image/jpeg" disabled={screenshotDisabled}
          onChange={(event) => {
            const files = Array.from(event.currentTarget.files || []);
            event.currentTarget.value = "";
            void checkImage(files, screenshotModel.current);
          }} />
        <button type="button" disabled={screenshotDisabled} onClick={() => {
          screenshotModel.current = workspace.state!.model_id;
          screenshotInput.current?.click();
        }}
          title="只发送一张 PNG 或 JPEG（最多 5 MiB）给当前模型，不附带草稿、引用和历史">选图并发送核对</button>
        {workspace.before && <button type="button" onClick={() => void workspace.older()}>加载本段更早原文</button>}
        {workspace.state?.focus && <button type="button" onClick={() => { setHistoryTopic(workspace.state!.focus!.topic_id); setHistoryOpen(true); }}>当前话题：{workspace.state.focus.title}</button>}
        {organizing && (organizing.pending > 0 || organizing.running_batch_id || organizing.failed > 0 || organizing.index_failed_count > 0) && <span className="history-organization-status">待整理 {organizing.pending} · 整理失败 {organizing.failed} · 原文索引失败 {organizing.index_failed_count}</span>}
        {organizing?.running_batch_id && <button type="button" onClick={() => void inspectBatch(organizing.running_batch_id!)}>查看整理状态</button>}
        {batchIds.map((id) => <span key={id}><button type="button" onClick={() => void inspectBatch(id)}>查看整理错误</button><button type="button" disabled={retrying !== null} onClick={() => void retryHistory(id, "batch")}>重试整理</button></span>)}
        {organizing?.index_failed_turn_ids.map((id) => <button key={id} type="button" disabled={retrying !== null} onClick={() => void retryHistory(id, "turn")}>重试原文索引</button>)}
        {organizing?.blocked_reason && <span role="status">{organizing.blocked_reason}</span>}
        {organizerError && <span role="alert">{organizerError}</span>}{organizerMessage && <span role="status">{organizerMessage}</span>}
      </>}
      onFocusTask={onFocusTask} results={results.results} resultErrors={results.errors} resultsLoading={results.loading} onRetryResults={(runId) => void results.refreshRun(runId)} assistantPreviewFor={results.previewFor} onRetryAssistantPreview={results.retryPreview}
      renderSources={(message) => <>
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
    {historyOpen && <AssistantHistory initialTopicId={historyTopic} onClose={() => setHistoryOpen(false)} onContinue={(target, title) => setContinueReference({ target, title })} onOpenWork={(ref) => { setHistoryOpen(false); onOpenWork(ref); }} />}
    {models && <Dialog title="选择助理模型" onClose={() => setModels(null)}><p className="muted">用于后续消息，当前运行保持原模型。</p><div className="menu-actions">{models.map((model) => <button key={model} type="button" disabled={modelBusy} aria-pressed={workspace.state?.model_id === model} onClick={() => void changeModel(model)}>{model}</button>)}</div>{modelError && <p role="alert">{modelError}</p>}</Dialog>}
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
