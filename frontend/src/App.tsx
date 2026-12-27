import { Activity, useCallback, useEffect, useEffectEvent, useMemo, useState, type ReactNode } from "react";
import type { DesktopControls } from "./desktop/DesktopRoot";
import { desktopLocal } from "./desktop/transport";
import { deleteSession, getRuntimeSettings, getSession, reconnectMcp, toggleSkill, toggleTool, updateSession } from "./api";
import { AssistantWorkspace } from "./AssistantWorkspace";
import { BackgroundTasks } from "./BackgroundTasks";
import { ChatWorkspace } from "./ChatWorkspace";
import { Dialog } from "./Dialog";
import { OperationsWorkspace } from "./OperationsWorkspace";
import { OpenRunDiagnostic } from "./OperationsLink";
import { localOperations, type OperationsPage, type OperationsTarget } from "./operationsApi";
import { NotificationCenter } from "./NotificationCenter";
import { PersonalTasks } from "./PersonalTasks";
import { SearchDialog } from "./SearchDialog";
import { SessionList, SessionMenu } from "./SessionList";
import { SettingsPanel } from "./SettingsPanel";
import { GoogleConfirmation } from "./GoogleConfirmation";
import { BrowserNotificationDelivery } from "./notificationDelivery";
import { useDraft } from "./useDraft";
import { useNotifications } from "./useNotifications";
import { useSessionWorkspace } from "./useSessionWorkspace";
import { exportMarkdown, readPreference, writePreference } from "./preferences";
import type { NotificationItem, RuntimeSettings, SearchHit, SessionSummary, WorkTarget } from "./types";

type ActiveWorkspace = "chat" | "assistant" | "tasks" | "notifications" | "background" | "operations";

const backLabels = { assistant: "返回助理", chat: "返回对话", notifications: "返回通知", tasks: "返回事务", background: "返回上一级", operations: "返回运行维护" };

function backgroundLocation(url = new URL(window.location.href)) {
  const kind = url.searchParams.get("work");
  const id = url.searchParams.get("work_id");
  const target: WorkTarget | null = id && (kind === "source" || kind === "attention" || kind === "job" ||
    kind === "check" || kind === "collection" || kind === "event" || kind === "report") ? { kind, id } : null;
  return {
    target,
    active: url.searchParams.get("workspace") === "background",
    jobId: url.searchParams.get("job"),
    executionId: url.searchParams.get("execution"),
  };
}

export function App({ desktop, connectionKey = window.location.origin }: { desktop?: DesktopControls; connectionKey?: string } = {}) {
  // 新连接重新装配工作区，旧连接的水位、导航和预览都不能复用。
  return <ConnectedApp key={`${desktop?.mode ?? "web"}:${connectionKey}`} desktop={desktop} />;
}

function ConnectedApp({ desktop }: { desktop?: DesktopControls }) {
  const local = desktop ? desktop.mode === "local" && desktopLocal() : localOperations();
  const [operationsPage, setOperationsPage] = useState<OperationsPage>({ kind: "health" });
  const workspace = useSessionWorkspace();
  const { selected, selectedId } = workspace;
  const { draft, setDraft, storageFailed } = useDraft(selectedId || undefined);
  const [theme, setTheme] = useState<"light" | "dark">(() => {
    const fallback = desktop ? "dark" : "light";
    try { return (localStorage.getItem("dotclaw.theme") ?? fallback) === "dark" ? "dark" : "light"; }
    catch { return fallback; }
  });
  const [collapsed, setCollapsed] = useState(() => readPreference("dotclaw.sidebar.v1", window.innerWidth < 1024));
  const [mobileNav, setMobileNav] = useState(false);
  const [activeWorkspace, setActiveWorkspace] = useState<ActiveWorkspace>(() => backgroundLocation().active ? "background" : desktop ? "assistant" : "chat");
  const [backgroundJobId, setBackgroundJobId] = useState<string | null>(() => backgroundLocation().jobId);
  const [backgroundExecutionId, setBackgroundExecutionId] = useState<string | null>(() => backgroundLocation().executionId);
  const [sourceEntry, setSourceEntry] = useState(0);
  const [workTarget, setWorkTarget] = useState<WorkTarget | null>(() => backgroundLocation().target);
  const [trail, setTrail] = useState<Array<{ page: ActiveWorkspace; jobId: string | null; executionId: string | null; target: WorkTarget | null }>>([]);
  const [assistantWake, setAssistantWake] = useState(0);
  const [locateId, setLocateId] = useState<number | null>(null);
  const [chatResetKey, setChatResetKey] = useState(0);
  const [focusTaskId, setFocusTaskId] = useState<string | null>(null);
  const [focusNotificationId, setFocusNotificationId] = useState<number | null>(null);
  const [taskRefreshRevision, setTaskRefreshRevision] = useState(0);
  const [targetMessage, setTargetMessage] = useState<string | null>(null);
  const [controlExecutionId, setControlExecutionId] = useState<string | null>(null);
  const [followupTargetId, setFollowupTargetId] = useState<number | null>(null);
  const [highlight, setHighlight] = useState<string | null>(null);
  const handleTargetMessageHandled = useCallback(() => setTargetMessage(null), []);
  const handleHighlighted = useCallback((id: string) => setHighlight(id || null), []);
  const delivery = useMemo(() => new BrowserNotificationDelivery(), []);
  function openNotification(item: NotificationItem) {
    if (item.kind === "operations") return;
    if (item.kind === "followup") { setActiveWorkspace("assistant");
      if (desktop) setLocateId(item.id); else setFollowupTargetId(item.id);
      return; }
    if (item.kind === "background" && item.background_job_id) { selectBackground(item.background_job_id, item.background_execution_id || null); return; }
    setActiveWorkspace("tasks");
    if (item.kind === "reminder" && item.members[0]) setFocusTaskId(item.members[0].task_id);
    if (item.kind === "recovery_summary") setFocusNotificationId(item.id);
  }
  const notifications = useNotifications(delivery, openNotification);
  const onWake = useEffectEvent(() => {
    const action = desktop?.action;
    if (!action) return;
    setMobileNav(false);
    if (action.kind === "settings") void loadSettings();
    else if (action.item) openNotification(action.item);
    else if (action.kind === "notifications") setActiveWorkspace("notifications");
    else {
      setActiveWorkspace("assistant");
      setAssistantWake((value) => value + 1);
    }
  });
  useEffect(() => { onWake(); }, [desktop?.action]);
  function selectBackground(jobId: string | null, executionId: string | null, push = true, target: WorkTarget | null = null): void {
    setWorkTarget(target);
    setBackgroundJobId(jobId); setBackgroundExecutionId(executionId); setActiveWorkspace("background");
    // 桌面在当前连接内返回，避免把上一台服务的对象编号带入新服务。
    if (desktop) {
      if (!jobId && !executionId && !target) setTrail([]);
      else if (push) {
        const previous = { page: activeWorkspace, jobId: backgroundJobId, executionId: backgroundExecutionId, target: workTarget };
        setTrail((stack) => activeWorkspace === "background" ? [...stack, previous] : [previous]);
      }
      return;
    }
    const url = new URL(window.location.href);
    url.searchParams.set("workspace", "background");
    if (jobId) url.searchParams.set("job", jobId); else url.searchParams.delete("job");
    if (executionId) url.searchParams.set("execution", executionId); else url.searchParams.delete("execution");
    if (target) { url.searchParams.set("work", target.kind); url.searchParams.set("work_id", target.id); }
    else { url.searchParams.delete("work"); url.searchParams.delete("work_id"); }
    const fromWork = push ? activeWorkspace === "background" : window.history.state?.fromWork;
    window.history[push ? "pushState" : "replaceState"]({ ...window.history.state, fromWork }, "", `${url.pathname}${url.search}${url.hash}`);
  }
  function openOperations(page: OperationsPage) {
    if (!local) return;
    setOperationsPage(page);
    setActiveWorkspace("operations");
    setMobileNav(false);
  }
  function openOriginal(target: OperationsTarget) {
    if (target === "sources") {
      // 桌面标签会保留筛选，只在明确从维护页定位来源时重新选中采集列表。
      setSourceEntry((n) => n + 1);
      selectBackground(null, null);
      return;
    }
    switch (target.kind) {
      case "session": void openSourceSession(target.id); break;
      case "execution": selectBackground(null, target.id); break;
      case "task": openTask(target.id); break;
      case "source": case "attention": case "job": case "check": case "event": case "collection": case "report":
        openWork(target); break;
    }
  }
  function openWork(target: WorkTarget) {
    selectBackground(null, null, true, target);
  }
  function backToWork() {
    if (desktop) {
      const last = trail.at(-1);
      if (!last) { selectBackground(null, null, false); return; }
      setTrail(trail.slice(0, -1));
      setActiveWorkspace(last.page);
      setBackgroundJobId(last.jobId); setBackgroundExecutionId(last.executionId); setWorkTarget(last.target);
      return;
    }
    if (window.history.state?.fromWork) window.history.back();
    else selectBackground(null, null, false);
  }
  function openTask(taskId: string): void {
    setFocusTaskId(taskId); setActiveWorkspace("tasks");
    if (desktop) return;
    const url = new URL(window.location.href);
    url.searchParams.delete("workspace"); url.searchParams.delete("job"); url.searchParams.delete("execution");
    url.searchParams.delete("work"); url.searchParams.delete("work_id");
    window.history.replaceState(window.history.state, "", `${url.pathname}${url.search}${url.hash}`);
  }
  async function openSourceSession(sessionId: string): Promise<void> {
    setSearchError("");
    try {
      const session = workspace.sessions.find((item) => item.id === sessionId) || await getSession(sessionId);
      await open(session);
    } catch (error) { setSearchError(error instanceof Error ? error.message : "无法打开来源会话"); }
  }
  useEffect(() => {
    if (desktop || activeWorkspace === "background") return;
    setSourceEntry(0);
    const url = new URL(window.location.href);
    if (url.searchParams.get("workspace") !== "background" && !url.searchParams.has("job") && !url.searchParams.has("execution")) return;
    url.searchParams.delete("workspace"); url.searchParams.delete("job"); url.searchParams.delete("execution");
    url.searchParams.delete("work"); url.searchParams.delete("work_id");
    window.history.replaceState(window.history.state, "", `${url.pathname}${url.search}${url.hash}`);
    setBackgroundJobId(null); setBackgroundExecutionId(null);
  }, [activeWorkspace]);
  useEffect(() => {
    const url = new URL(window.location.href);
    if (desktop || url.searchParams.get("workspace") !== "assistant") return;
    const rawId = url.searchParams.get("notification");
    if (!rawId || !/^\d+$/.test(rawId) || Number(rawId) < 1) return;
    setActiveWorkspace("assistant"); setFollowupTargetId(Number(rawId));
    url.searchParams.delete("notification"); url.searchParams.delete("workspace");
    window.history.replaceState(window.history.state, "", `${url.pathname}${url.search}${url.hash}`);
  }, []);
  useEffect(() => {
    if (desktop) return;
    const onPopState = () => {
      const location = backgroundLocation();
      setWorkTarget(location.target);
      if (location.active) { setActiveWorkspace("background"); setBackgroundJobId(location.jobId); setBackgroundExecutionId(location.executionId); }
      else { setBackgroundJobId(null); setBackgroundExecutionId(null); setActiveWorkspace("chat"); }
    };
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, []);
  const [pinned, setPinned] = useState<string[]>(() => {
    const value = readPreference<unknown>("dotclaw.pins.v1", []);
    return Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : [];
  });
  const [searchOpen, setSearchOpen] = useState(false);
  const [searchError, setSearchError] = useState("");
  const [menu, setMenu] = useState<SessionSummary | null>(null);
  const [deleting, setDeleting] = useState<SessionSummary | null>(null);
  const [actionBusy, setActionBusy] = useState(false);
  const [actionError, setActionError] = useState("");
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [settings, setSettings] = useState<RuntimeSettings | null>(null);
  const [settingsLoading, setSettingsLoading] = useState(false);
  const [settingsBusy, setSettingsBusy] = useState<string | null>(null);
  const [settingsError, setSettingsError] = useState("");

  useEffect(() => { try { localStorage.setItem("dotclaw.theme", theme); } catch { /* 外观仍在本页生效。 */ } }, [theme]);
  useEffect(() => { writePreference("dotclaw.sidebar.v1", collapsed); }, [collapsed]);
  useEffect(() => { writePreference("dotclaw.pins.v1", pinned); }, [pinned]);
  useEffect(() => {
    if (workspace.loading || workspace.loadError) return;
    setPinned((current) => current.filter((id) => workspace.sessions.some((session) => session.id === id)));
  }, [workspace.loading, workspace.loadError, workspace.sessions]);

  function startNew(): void {
    setActiveWorkspace("chat");
    workspace.startNew();
    setMobileNav(false);
    setSearchError("");
    setChatResetKey((value) => value + 1);
  }
  async function open(session: SessionSummary): Promise<void> {
    setActiveWorkspace("chat");
    setMobileNav(false);
    setSearchError("");
    await workspace.open(session);
  }
  async function changeSession(changes: { title?: string; archived?: boolean }): Promise<void> {
    if (!menu) return;
    setActionBusy(true); setActionError("");
    try {
      const updated = await updateSession(menu.id, changes);
      workspace.upsert(updated); setMenu(null);
      if (changes.archived && selectedId === menu.id) workspace.startNew();
    } catch (error) { setActionError(error instanceof Error ? error.message : "修改会话失败"); }
    finally { setActionBusy(false); }
  }
  async function confirmDelete(): Promise<void> {
    if (!deleting) return;
    const session = deleting; setActionBusy(true); setActionError("");
    try {
      await deleteSession(session.id); workspace.remove(session.id); setDraft("", session.id);
      setPinned((current) => current.filter((id) => id !== session.id));
      setDeleting(null);
    } catch (error) { setActionError(error instanceof Error ? error.message : "删除会话失败"); }
    finally { setActionBusy(false); }
  }
  async function exportSession(session: SessionSummary): Promise<void> {
    setActionError("");
    try { await exportMarkdown(await getSession(session.id), ["running", "stopping"].includes(workspace.views[session.id]?.phase)); setMenu(null); }
    catch (error) { setActionError(error instanceof Error ? error.message : "导出会话失败"); }
  }
  async function selectSearch(hit: SearchHit): Promise<void> {
    setSearchOpen(false);
    setSearchError("");
    try {
      const session = workspace.sessions.find((item) => item.id === hit.session_id) || await getSession(hit.session_id);
      await open(session);
      setTargetMessage(hit.message_id);
    } catch (error) { setSearchError(error instanceof Error ? error.message : "读取搜索结果失败"); }
  }
  async function loadSettings(): Promise<void> {
    setSettingsOpen(true); setMobileNav(false); setSettingsLoading(true); setSettingsError("");
    try { setSettings(await getRuntimeSettings()); }
    catch (error) { setSettingsError(error instanceof Error ? error.message : "读取设置失败"); }
    finally { setSettingsLoading(false); }
  }
  async function settingAction(key: string, action: () => Promise<RuntimeSettings>): Promise<void> {
    if (settingsBusy) return;
    setSettingsBusy(key); setSettingsError("");
    try { setSettings(await action()); }
    catch (error) { setSettingsError(error instanceof Error ? error.message : "更新设置失败"); }
    finally { setSettingsBusy(null); }
  }

  const activeIds = Object.entries(workspace.views).filter(([, value]) => ["running", "stopping", "suspended", "recoverable"].includes(value.phase)).map(([id]) => id);
  const origin = trail.at(-1);
  function page(id: ActiveWorkspace, children: ReactNode) {
    if (!desktop) return activeWorkspace === id && children;
    return <Activity mode={activeWorkspace === id ? "visible" : "hidden"}><div className="desktop-page">{children}</div></Activity>;
  }
  const content = <>
    <OpenRunDiagnostic.Provider value={local ? (runId) => openOperations({ kind: "runs", runId }) : undefined}>
    <main onClick={desktop ? (event) => {
      if (event.defaultPrevented || !(event.target instanceof Element)) return;
      const link = event.target.closest<HTMLAnchorElement>("a[href]");
      if (!link) return;
      const url = new URL(link.href, location.href);
      if (url.origin !== location.origin || url.pathname !== "/") return;
      const next = backgroundLocation(url);
      if (next.active) { event.preventDefault(); selectBackground(next.jobId, next.executionId, true, next.target); }
    } : undefined} className={`workspace ${activeWorkspace === "chat" && !selected && !workspace.view.messages.length ? "workspace--new" : ""}`}>
      {/* 维护页只在选中时挂载，离开标签即销毁预览和未完成请求。 */}
      {local && activeWorkspace === "operations" && page("operations", <OperationsWorkspace initialPage={operationsPage}
        onOpenNavigation={() => setMobileNav(true)} onOpenTarget={openOriginal} />)}
      {page("tasks", <PersonalTasks onNavigateWork={openWork} onOpenNavigation={() => setMobileNav(true)} focusTaskId={focusTaskId} focusNotificationId={focusNotificationId} refreshRevision={taskRefreshRevision} onFocusHandled={() => { setFocusTaskId(null); setFocusNotificationId(null); }} onOpenBackground={(id) => selectBackground(id, null)} />)}
      {page("background", <BackgroundTasks key={sourceEntry} initialType={sourceEntry ? "collection" : undefined} backLabel={origin ? backLabels[origin.page] : undefined} target={workTarget} onWork={openWork} onBack={backToWork} jobId={backgroundJobId} executionId={backgroundExecutionId} onSelect={(jobId, executionId) => selectBackground(jobId, executionId, !jobId || (jobId !== backgroundJobId && !(backgroundExecutionId && !backgroundJobId)))} onOpenTask={openTask} onOpenNavigation={() => setMobileNav(true)} onOpenSourceSession={openSourceSession} />)}
      {page("notifications", <NotificationCenter onOpenIncident={local ? (id) => openOperations({ kind: "incident", id }) : undefined} desktopMode={desktop?.mode} onOpenConnection={() => void loadSettings()} onNavigateWork={openWork} onHandleBackground={(id) => { setActiveWorkspace("assistant"); setControlExecutionId(id); }} onOpenNavigation={() => setMobileNav(true)} revision={notifications.revision} unreadCount={notifications.unreadCount} connectionError={notifications.connectionError} permission={notifications.permission} permissionPending={notifications.permissionPending} permissionError={notifications.permissionError} capabilities={notifications.capabilities} onEnableSystemNotifications={() => void notifications.enableSystemNotifications()} onReplyToFollowup={(id) => { setActiveWorkspace("assistant"); setFollowupTargetId(id); }} onRefresh={notifications.refresh} onOpenTask={openTask} onOpenBackground={(jobId, executionId) => selectBackground(jobId, executionId)} onOpenSummary={(id) => { setFocusNotificationId(id); setActiveWorkspace("tasks"); }} />)}
      <div className={desktop ? "desktop-conversation" : "workspace-panel"} hidden={activeWorkspace !== "chat"}>
        <ChatWorkspace workspace={workspace} active={activeWorkspace === "chat"} resetErrorKey={chatResetKey} draft={draft} setDraft={setDraft} storageFailed={storageFailed} theme={theme} onToggleTheme={() => setTheme(theme === "light" ? "dark" : "light")}
          onOpenNavigation={() => setMobileNav(true)} onOpenSessionMenu={(session) => { setActionError(""); setMenu(session); }} externalError={searchError} targetMessage={targetMessage} highlight={highlight}
          onTargetMessageHandled={handleTargetMessageHandled} onHighlighted={handleHighlighted} />
      </div>
      <div className={desktop ? "desktop-conversation" : "workspace-panel"} hidden={activeWorkspace !== "assistant"}>
        <AssistantWorkspace desktopMode={desktop?.mode} wakeRevision={assistantWake} locateNotificationId={locateId} onLocated={() => setLocateId(null)} onNavigateWork={openWork} controlExecutionId={controlExecutionId} onControlExecution={setControlExecutionId} active={activeWorkspace === "assistant"} theme={theme} onToggleTheme={() => setTheme(theme === "light" ? "dark" : "light")}
          onOpenNavigation={() => setMobileNav(true)} onFocusTask={(id) => { setFocusTaskId(id); setActiveWorkspace("tasks"); }}
          onOpenWork={(ref) => { if (ref.kind === "personal_task") openTask(ref.entity_id); else if (ref.kind === "reminder") { if (ref.task_id) openTask(ref.task_id); else setActiveWorkspace("tasks"); } else if (ref.kind === "background_job") selectBackground(ref.entity_id, null); else if (ref.kind === "background_execution") selectBackground(null, ref.entity_id); }}
          onOperationsCommitted={() => setTaskRefreshRevision((value) => value + 1)} notificationRevision={notifications.revision} targetNotificationId={followupTargetId} onTargetNotificationHandled={() => setFollowupTargetId(null)} />
      </div>
    </main>
    </OpenRunDiagnostic.Provider>
    {searchOpen && <SearchDialog onClose={() => setSearchOpen(false)} onSelect={(hit) => void selectSearch(hit)} />}
    {menu && <SessionMenu session={menu} pinned={pinned.includes(menu.id)} busy={actionBusy} error={actionError} onClose={() => setMenu(null)} onUpdate={changeSession}
      onPin={() => { setPinned((current) => current.includes(menu.id) ? current.filter((id) => id !== menu.id) : [...current, menu.id]); setMenu(null); }}
      onExport={() => void exportSession(menu)} onDelete={() => { setDeleting(menu); setMenu(null); setActionError(""); }} />}
    {deleting && <Dialog title="删除会话" onClose={() => { if (!actionBusy) setDeleting(null); }}>
      <p>删除“{deleting.title}”及其运行记录，无法恢复。</p>
      {actionError && <p className="inline-error" role="alert">{actionError}</p>}
      <footer className="dialog-actions"><button data-initial-focus autoFocus type="button" className="secondary-button" disabled={actionBusy} onClick={() => setDeleting(null)}>取消</button>{actionError && <button type="button" onClick={() => { void open(deleting); setDeleting(null); }}>打开会话处理运行</button>}<button type="button" className="danger-button" disabled={actionBusy} onClick={() => void confirmDelete()}>确认删除</button></footer>
    </Dialog>}
    {settingsOpen && <SettingsPanel desktop={desktop} theme={theme} onTheme={setTheme} settings={settings} loading={settingsLoading} busyKey={settingsBusy} error={settingsError} onRetry={() => void loadSettings()} onClose={() => setSettingsOpen(false)} onToggleTool={(name, enabled) => void settingAction(name, () => toggleTool(name, enabled))} onToggleSkill={(name, enabled) => void settingAction(name, () => toggleSkill(name, enabled))} onReconnectMcp={() => void settingAction("mcp", reconnectMcp)} />}
    {activeWorkspace === "assistant" && desktop?.mode !== "external" && <GoogleConfirmation />}
  </>;
  if (desktop) return desktop.layout({
    children: content, operationsEnabled: local, active: activeWorkspace, selectedId, theme, sessions: workspace.sessions, pinned, activeIds,
    preview: (id) => workspace.views[id]?.messages.find((item) => item.role === "user")?.content,
    unread: notifications.unreadCount, syncError: notifications.connectionError, loading: workspace.loading,
    sessionError: workspace.loadError, onRetrySessions: workspace.loadSessions,
    onNew: startNew, onOpen: (session) => void open(session), onMenu: (session) => { setActionError(""); setMenu(session); },
    onNavigate: (id) => id === "operations" ? openOperations({ kind: "health" }) : setActiveWorkspace(id), onSettings: () => void loadSettings(), onSelectHit: (hit) => void selectSearch(hit),
  });

  const navigation = <>
    <div className="brand-row"><strong className="brand-name">dotClaw</strong><button type="button" aria-label="折叠侧栏" onClick={() => { setCollapsed(!collapsed); setMobileNav(false); }}>◧</button></div>
    <button className="nav-action" type="button" aria-label="新对话" onClick={startNew}><span aria-hidden="true">＋</span><span>新对话</span></button>
    <button className="nav-action" type="button" aria-label="搜索对话" onClick={() => { setSearchOpen(true); setMobileNav(false); }}><span aria-hidden="true">⌕</span><span>搜索对话</span></button>
    <button className="nav-action" type="button" aria-label="个人助理" aria-pressed={activeWorkspace === "assistant"} onClick={() => { setActiveWorkspace("assistant"); setMobileNav(false); }}><span aria-hidden="true">✦</span><span>个人助理</span></button>
    <button className="nav-action" type="button" aria-label="事务" aria-pressed={activeWorkspace === "tasks"} onClick={() => { setActiveWorkspace("tasks"); setMobileNav(false); }}><span aria-hidden="true">✓</span><span>事务</span></button>
    <button className="nav-action" type="button" aria-label="后台任务" aria-pressed={activeWorkspace === "background"} onClick={() => { selectBackground(null, null); setMobileNav(false); }}><span aria-hidden="true">◷</span><span>后台任务</span></button>
    {local && <button className="nav-action" type="button" aria-label="运行维护" aria-pressed={activeWorkspace === "operations"}
      onClick={() => openOperations({ kind: "health" })}><span aria-hidden="true">⚙</span><span>运行维护</span></button>}
    <button className="nav-action" type="button" aria-pressed={activeWorkspace === "notifications"} aria-label={`通知${notifications.unreadCount ? `，${notifications.unreadCount} 条未读` : ""}`} onClick={() => { setActiveWorkspace("notifications"); setMobileNav(false); }}><span aria-hidden="true">♢</span><span>通知 {notifications.unreadCount > 0 ? `(${notifications.unreadCount})` : ""}</span></button>
    <SessionList sessions={workspace.sessions} selectedId={selectedId || undefined} pinned={pinned}
      activeIds={activeIds}
      onSelect={(session) => void open(session)} onMenu={(session) => { setActionError(""); setMenu(session); }} />
    <button className="nav-action settings-entry" type="button" aria-label="设置" onClick={() => void loadSettings()}><span aria-hidden="true">⚙</span><span>设置</span></button>
  </>;

  return <div className={`app-shell ${collapsed ? "sidebar-collapsed" : ""}`} data-theme={theme}>
    <aside className="sidebar" aria-label="工作区导航">{navigation}</aside>
    {mobileNav && <Dialog title="会话导航" className="mobile-navigation" onClose={() => setMobileNav(false)}>{navigation}</Dialog>}
    {content}
  </div>;
}
