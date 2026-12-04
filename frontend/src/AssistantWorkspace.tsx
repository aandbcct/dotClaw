import { useEffect, useRef, useState } from "react";
import { ApiError, ensureAssistantSession, getAssistantContactPreferences, getAssistantFollowupMessage, getRuntimeSettings, listAssistantFollowupMessages, updateAssistantContactPreferences } from "./api";
import { ChatWorkspace } from "./ChatWorkspace";
import { Dialog } from "./Dialog";
import { useDraft } from "./useDraft";
import { useAssistantResults } from "./useAssistantResults";
import { useSessionWorkspace } from "./useSessionWorkspace";
import type { FollowupContactPreferences, FollowupMessage, FollowupPreferencesRequest } from "./types";
import "./assistant-workspace.css";

const ASSISTANT_SESSION_ID = "personal-assistant";
const ASSISTANT_PREFERENCE_KEY = "dotclaw.last-assistant-session.v1";
type Workspace = ReturnType<typeof useSessionWorkspace>;

/** 助理固定入口长驻；切换工作区时不卸载其运行观察和审批状态。 */
export function AssistantWorkspace({
  workspace,
  active: enabled,
  theme,
  onToggleTheme,
  onOpenNavigation,
  onFocusTask,
  onOperationsCommitted,
  notificationRevision = 0,
  targetNotificationId,
  onTargetNotificationHandled,
}: {
  workspace: Workspace;
  active: boolean;
  theme: "light" | "dark";
  onToggleTheme: () => void;
  onOpenNavigation: () => void;
  onFocusTask: (taskId: string) => void;
  onOperationsCommitted: () => void;
  notificationRevision?: number;
  targetNotificationId?: number | null;
  onTargetNotificationHandled?: () => void;
}) {
  const [entry, setEntry] = useState<{ status: "loading" | "ready" | "error"; error: string }>({ status: "loading", error: "" });
  const [retry, setRetry] = useState(0);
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
  const [targetMessage, setTargetMessage] = useState<string | null>(null);
  const [targetMessageRevision, setTargetMessageRevision] = useState(0);
  const [preferencesOpen, setPreferencesOpen] = useState(false);
  const workspaceRef = useRef(workspace);
  workspaceRef.current = workspace;
  const { draft, setDraft, storageFailed } = useDraft(ASSISTANT_SESSION_ID);
  const selectedView = workspace.selectedId ? workspace.views[workspace.selectedId] : undefined;
  const runIds = Array.from(new Set([
    ...workspace.view.messages.flatMap((message) => message.run_ids || []),
    ...(workspace.view.runId ? [workspace.view.runId] : []),
  ]));
  const activities = selectedView?.activitiesByRunId || {};
  const results = useAssistantResults(runIds, activities, onOperationsCommitted);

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
      } catch (error) { if (current) setFollowupError(error instanceof Error ? error.message : "同步跟进消息失败"); }
    })();
    return () => { current = false; };
  }, [notificationRevision]);

  useEffect(() => {
    if (!targetNotificationId) return;
    let current = true;
    const id = targetNotificationId;
    setReplyReference(null);
    setTargetMessage(`followup-message-${id}`);
    setTargetMessageRevision((revision) => revision + 1);
    const loaded = followupMessagesRef.current.find((item) => item.id === id);
    void (loaded ? Promise.resolve(loaded) : getAssistantFollowupMessage(id)).then((item) => {
      if (!current) return;
      setFollowupMessages((existing) => [...new Map([...existing, item].map((entry) => [entry.id, entry])).values()].sort((a, b) => a.id - b.id));
      if (item.task_refs.length) {
        setReplyReference({ notificationId: item.id, title: item.task_refs[0].title, body: item.body });
        setFollowupError("");
      } else {
        setReplyReference(null);
        setFollowupError("这条跟进关联的事务已删除或不可用。");
      }
    }).catch((error) => { if (current) { setFollowupError(error instanceof ApiError && error.status === 404 ? "这条跟进已删除或不可用。" : error instanceof Error ? error.message : "无法读取目标跟进"); setTargetMessage(null); } })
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
    setTargetMessage(`followup-message-${notificationId}`);
    setTargetMessageRevision((revision) => revision + 1);
    setFollowupError("");
    if (followupMessagesRef.current.some((item) => item.id === notificationId)) return;
    setFollowupError("正在读取这条跟进…");
    try {
      const item = await getAssistantFollowupMessage(notificationId);
      setFollowupMessages((existing) => [...new Map([...existing, item].map((entry) => [entry.id, entry])).values()].sort((a, b) => a.id - b.id));
      setFollowupError(item.task_refs.length ? "" : "这条跟进关联的事务已删除或不可用。");
    } catch (error) {
      setFollowupError(error instanceof ApiError && error.status === 404 ? "这条跟进已删除或不可用。" : error instanceof Error ? error.message : "无法读取目标跟进");
      setTargetMessage(null);
    }
  }

  useEffect(() => {
    if (!enabled) return;
    let mounted = true;
    setEntry({ status: "loading", error: "" });
    void (async () => {
      try {
        const detail = await ensureAssistantSession();
        if (!mounted) return;
        workspaceRef.current.upsert(detail);
        await workspaceRef.current.open(detail);
        if (mounted) setEntry({ status: "ready", error: "" });
      } catch (error) {
        if (mounted) setEntry({ status: "error", error: error instanceof Error ? error.message : "助理入口暂时无法打开" });
      }
    })();
    return () => { mounted = false; };
  }, [enabled, retry]);

  return <>
  <ChatWorkspace
    workspace={workspace}
    assistantMode
    active={enabled}
    ready={entry.status === "ready" && workspace.selectedId === ASSISTANT_SESSION_ID}
    statusMessage={entry.status === "loading" ? "正在准备固定助理会话…" : entry.status === "error" ? entry.error : ""}
    onRetryEntry={() => setRetry((value) => value + 1)}
    showRetryEntry={entry.status === "error"}
    draft={draft}
    setDraft={setDraft}
    storageFailed={storageFailed}
    theme={theme}
    onToggleTheme={onToggleTheme}
    onOpenNavigation={onOpenNavigation}
    onFocusTask={onFocusTask}
    results={results.results}
    resultErrors={results.errors}
    resultsLoading={results.loading}
    onRetryResults={(runId) => void results.refreshRun(runId)}
    assistantPreviewFor={results.previewFor}
    onRetryAssistantPreview={results.retryPreview}
    followupMessages={followupMessages}
    replyReference={replyReference}
    targetMessage={targetMessage}
    targetMessageRevision={targetMessageRevision}
    onTargetMessageHandled={() => setTargetMessage(null)}
    onReplyToFollowup={(notificationId, title) => {
      const message = followupMessages.find((item) => item.id === notificationId);
      if (message) setReplyReference({ notificationId, title, body: message.body });
    }}
    onJumpToFollowup={(notificationId) => void jumpToFollowup(notificationId)}
    onClearReplyReference={() => setReplyReference(null)}
    onReplyReferenceAccepted={(notificationId) => setReplyReference((current) => current?.notificationId === notificationId ? null : current)}
    onOpenFollowupSettings={() => setPreferencesOpen(true)}
    onLoadOlderFollowups={() => void loadOlderFollowups()}
    canLoadOlderFollowups={followupBefore !== null}
    loadingFollowups={followupLoading}
    externalError={followupError}
  />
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

export { ASSISTANT_PREFERENCE_KEY };
