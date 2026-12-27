import { useEffect, useRef, useState } from "react";
import { createSession, getWorkspaceOptions, resolveApproval, resumeDelegation, resumeRun, switchSessionModel } from "./api";
import { CreateSessionDialog } from "./CreateSessionDialog";
import { Dialog } from "./Dialog";
import { SearchSources } from "./SearchSources";
import { ConversationPanel } from "./ConversationPanel";
import { useSessionWorkspace } from "./useSessionWorkspace";
import type { AssistantRunResults, SessionSummary, WorkspaceOptions, FollowupMessage } from "./types";
import type { AssistantPreviewState } from "./useAssistantResults";

type Workspace = ReturnType<typeof useSessionWorkspace>;
interface ChatWorkspaceProps {
  workspace: Workspace;
  assistantMode?: boolean;
  active?: boolean;
  resetErrorKey?: number;
  ready?: boolean;
  statusMessage?: string;
  draft: string;
  setDraft: (value: string, targetId?: string) => void;
  storageFailed: boolean;
  theme: "light" | "dark";
  onToggleTheme: () => void;
  onOpenNavigation: () => void;
  onOpenSessionMenu?: (session: SessionSummary) => void;
  onFocusTask?: (taskId: string) => void;
  results?: AssistantRunResults[];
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
  onReplyReferenceAccepted?: (notificationId: number) => void;
  onJumpToFollowup?: (notificationId: number) => void;
  onOpenFollowupSettings?: () => void;
  onLoadOlderFollowups?: () => void;
  canLoadOlderFollowups?: boolean;
  loadingFollowups?: boolean;
}

function errorText(error: unknown): string { return error instanceof Error ? error.message : "请求失败，请稍后再试"; }

/** 普通工作台负责会话创建、选择与模型设置。 */
export function ChatWorkspace(props: ChatWorkspaceProps) {
  const { workspace, draft, setDraft, theme, onToggleTheme, onOpenNavigation, onOpenSessionMenu, resetErrorKey = 0, ...panelProps } = props;
  const { selected, selectedId, view } = workspace;
  const [options, setOptions] = useState<WorkspaceOptions | null>(null);
  const [nextChoice, setNextChoice] = useState<{ agent_id: string; model: string } | null>(null);
  const [advanced, setAdvanced] = useState(false);
  const [modelOpen, setModelOpen] = useState(false);
  const [modelError, setModelError] = useState("");
  const [modelBusy, setModelBusy] = useState(false);
  const [creating, setCreating] = useState(false);
  const [newError, setNewError] = useState("");
  const submitting = useRef(new Set<string>());
  const busy = Boolean(view.abandoningRunId) || workspace.isStreaming(selectedId) || ["running", "stopping", "suspended", "recoverable"].includes(view.phase);
  useEffect(() => { setNewError(""); setModelError(""); }, [selectedId, resetErrorKey]);
  async function loadOptions(): Promise<WorkspaceOptions> {
    const value = options || await getWorkspaceOptions();
    if (!value.models.length) throw new Error("没有可用的对话模型，请检查本地模型配置并重启");
    setOptions(value); return value;
  }
  async function submit(): Promise<void> {
    const content = draft.trim();
    const submissionKey = selectedId || "new";
    if (!content || busy || submitting.current.has(submissionKey) || props.ready === false) return;
    submitting.current.add(submissionKey);
    let id = selectedId;
    setNewError("");
    try {
      if (!id) {
        setCreating(true);
        const choices = await loadOptions();
        const created = await createSession(nextChoice || { agent_id: choices.default_agent_id, model: choices.default_model });
        id = created.id; workspace.upsert(created); setDraft(content, id); await workspace.open(created); setDraft("", "new");
      }
      setDraft("", id);
      await workspace.send(id, content);
    } catch (error) {
      if (id) workspace.patch(id, { error: errorText(error) }); else setNewError(errorText(error));
    } finally { submitting.current.delete(submissionKey); if (submissionKey === "new") setCreating(false); }
  }
  async function requestModel(): Promise<void> {
    setModelError("");
    try { await loadOptions(); setModelOpen(true); } catch (error) { setModelError(errorText(error)); }
  }
  async function changeModel(model: string): Promise<void> {
    if (!selected) { setNextChoice({ agent_id: nextChoice?.agent_id || options?.default_agent_id || "default", model }); setModelOpen(false); return; }
    setModelBusy(true); setModelError("");
    try { workspace.upsert(await switchSessionModel(selected.id, model)); setModelOpen(false); }
    catch (error) { setModelError(errorText(error)); } finally { setModelBusy(false); }
  }
  function control(messageId: string, runId: string, action: "approve" | "reject" | "delegation" | "resume"): void {
    if (!selectedId) return;
    const activity = view.activitiesByRunId[runId];
    if (!activity || view.runId !== runId || view.activeMessageId !== messageId) return;
    if ((action === "approve" || action === "reject") && activity.approval_id) void workspace.control(selectedId, messageId, runId, (callback, signal) => resolveApproval(activity.approval_id!, action === "approve", callback, signal));
    else if (action === "delegation" && activity.child_run_id) void workspace.control(selectedId, messageId, runId, (callback, signal) => resumeDelegation(activity.child_run_id!, callback, signal));
    else if (action === "resume") void workspace.control(selectedId, messageId, runId, (callback, signal) => resumeRun(runId, callback, signal));
  }
  return <>
    <ConversationPanel {...panelProps} draft={draft} setDraft={setDraft} assistantMode={false} conversationKey={selectedId || undefined}
      resetErrorKey={resetErrorKey} mediaModel={selected?.model || nextChoice?.model} mediaDisabled={modelBusy}
      createMediaSession={async (model, signal, onCreated) => {
        const choices = await loadOptions();
        signal.throwIfAborted();
        const created = await createSession({ agent_id: nextChoice?.agent_id || choices.default_agent_id, model, title: "附件问答" });
        workspace.upsert(created);
        signal.throwIfAborted();
        // 仅把原来的普通草稿迁到新会话，附件问题由弹窗独立保管。
        if (draft) { setDraft(draft, created.id); setDraft("", "new"); }
        onCreated(created.id);
        void workspace.open(created);
        return created.id;
      }}
      messages={view.messages} phase={view.phase} activity={view.activity} activitiesByRunId={view.activitiesByRunId}
      activeMessageId={view.activeMessageId} abandoningRunId={view.abandoningRunId} loading={workspace.loading || view.loading}
      error={newError || workspace.loadError || (!view.activeMessageId ? view.error : "")} detached={view.detached} busy={busy} streaming={workspace.isStreaming(selectedId)} creating={creating && !selectedId}
      onSubmit={submit} onStop={() => { if (selectedId) void workspace.stop(selectedId); }} onControl={control}
      onAbandon={(messageId, runId) => { if (selectedId) void workspace.abandon(selectedId, messageId, runId); }}
      onLoadRun={(runId) => { if (selectedId) void workspace.loadRunActivity(selectedId, runId); }}
      onCheckStatus={(runId) => { if (selectedId) void workspace.checkRunStatus(selectedId, runId); }}
      renderSources={(message) => selectedId && message.run_ids?.length ? <SearchSources sessionId={selectedId} runIds={message.run_ids} /> : null}
      extraHint={!selected && <button type="button" onClick={() => void loadOptions().then(() => setAdvanced(true)).catch((error) => setNewError(errorText(error)))}>智能体与模型</button>}
      header={<>
        <button className="menu-button" type="button" aria-label="打开会话列表" onClick={onOpenNavigation}>☰</button>
        <div className="model-context"><button className="model-selector" type="button" disabled={modelBusy || ["running", "stopping"].includes(view.phase) || props.ready === false} onClick={() => void requestModel()}>{selected?.model || nextChoice?.model || "dotClaw"} <span aria-hidden="true">⌄</span></button>{modelError && !modelOpen && <span role="alert">{modelError}</span>}</div>
        <span className="header-title" title={selected?.title}>{selected?.title || "新对话"}</span>
        <button className="icon-button theme-button" type="button" aria-label={theme === "light" ? "切换深色外观" : "切换浅色外观"} onClick={onToggleTheme}>{theme === "light" ? "☾" : "☀"}</button>
        {selected && onOpenSessionMenu && <button className="icon-button" type="button" aria-label="当前会话更多操作" onClick={() => onOpenSessionMenu(selected)}>⋯</button>}
      </>} />
    {advanced && options && <CreateSessionDialog options={options} onCancel={() => setAdvanced(false)} onCreate={(agent_id, model) => { setNextChoice({ agent_id, model }); setAdvanced(false); }} />}
    {modelOpen && options && <Dialog title="选择模型" className="model-dialog" onClose={() => setModelOpen(false)}>
      <p className="muted">用于后续新消息；当前运行保持原模型。智能体：{selected?.agent_id || nextChoice?.agent_id || options.default_agent_id}</p>
      <div className="menu-actions">{options.models.map((model) => <button type="button" aria-pressed={(selected?.model || nextChoice?.model || options.default_model) === model} disabled={modelBusy} key={model} onClick={() => void changeModel(model)}>{model}</button>)}</div>
      {modelError && <p role="alert">{modelError}</p>}
    </Dialog>}
  </>;
}
