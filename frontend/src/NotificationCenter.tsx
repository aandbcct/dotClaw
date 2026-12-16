import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, getNotification, listNotifications, markNotificationRead, retryNativeNotification } from "./api";
import { FollowupEvidence } from "./FollowupEvidence";
import "./notification-workspace.css";
import type { NotificationCapabilities, NotificationItem, WorkTarget } from "./types";

type Permission = "unsupported" | "default" | "denied" | "granted";

function timeLabel(value: string) {
  return new Date(value).toLocaleString("zh-CN", { dateStyle: "medium", timeStyle: "short" });
}

export function formatNotificationBody(kind: NotificationItem["kind"], body: string) {
  if (kind !== "reminder") return body;
  const match = /^提醒时间：([^；]+)(?:；事务截止：([^；]+))?$/.exec(body);
  if (!match) return body;
  const reminderDate = new Date(match[1]);
  if (!Number.isFinite(reminderDate.getTime())) return body;
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  const localTime = reminderDate.toLocaleString("zh-CN", { dateStyle: "medium", timeStyle: "short" });
  let formatted = `提醒时间：${localTime}（浏览器当地时间，${zone}）`;
  if (match[2]) {
    if (/^\d{4}-\d{2}-\d{2}$/.test(match[2])) formatted += `；事务截止：${match[2]}`;
    else if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/.test(match[2])) {
      const deadline = new Date(match[2]);
      if (!Number.isFinite(deadline.getTime())) return body;
      formatted += `；事务截止：${deadline.toLocaleString("zh-CN", { dateStyle: "medium", timeStyle: "short" })}（浏览器当地时间，${zone}）`;
    } else return body;
  }
  return formatted;
}

function taskStatus(status: string | null) {
  if (status === "pending") return "待办";
  if (status === "in_progress") return "进行中";
  if (status === "completed") return "已完成";
  if (status === "cancelled") return "已取消";
  return "事务已删除";
}

export function NotificationCenter({ onNavigateWork, onHandleBackground, onOpenTask, onOpenBackground = () => undefined, onOpenSummary, onReplyToFollowup = () => undefined, onRefresh, onOpenNavigation, revision, unreadCount, connectionError, permission, permissionPending, permissionError, capabilities, onEnableSystemNotifications }: {
  onOpenNavigation: () => void;
  onOpenTask: (taskId: string) => void;
  onNavigateWork?: (ref: WorkTarget) => void;
  onHandleBackground?: (executionId: string) => void;
  onOpenBackground?: (jobId: string, executionId: string | null) => void;
  onOpenSummary: (notificationId: number) => void;
  onReplyToFollowup?: (notificationId: number) => void;
  onRefresh: () => Promise<unknown>;
  revision: number;
  unreadCount: number;
  connectionError: string;
  permission: Permission;
  permissionPending: boolean;
  permissionError: string;
  capabilities?: NotificationCapabilities | null;
  onEnableSystemNotifications: () => void;
}) {
  const [items, setItems] = useState<NotificationItem[]>([]);
  const [selected, setSelected] = useState<NotificationItem | null>(null);
  const [unreadOnly, setUnreadOnly] = useState(false);
  const [next, setNext] = useState<number | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [error, setError] = useState("");
  const [actionPending, setActionPending] = useState<number | null>(null);
  const requestId = useRef(0);
  const selectedRequestId = useRef(0);
  const selectedRef = useRef(selected);
  selectedRef.current = selected;
  const filterRef = useRef(unreadOnly);
  filterRef.current = unreadOnly;

  function discardDenied(id: number) {
    setItems((current) => current.filter((item) => item.id !== id));
    setSelected((current) => current?.id === id ? null : current);
  }

  const loadLatest = useCallback(async (showLoading: boolean) => {
    const id = ++requestId.current;
    const selection = selectedRequestId.current;
    const detail = selectedRef.current;
    if (showLoading) setLoading(true);
    try {
      const page = await listNotifications({ unread_only: filterRef.current });
      if (id !== requestId.current || filterRef.current !== unreadOnly) return;
      if (detail && selection === selectedRequestId.current && (detail.kind === "background" || detail.kind === "followup")) {
        const updated = page.items.find((item) => item.id === detail.id)
          ?? (detail.kind === "followup" ? await getNotification(detail.id) : detail);
        if (id !== requestId.current) return;
        if (selection === selectedRequestId.current) {
          setSelected((current) => current?.id === updated.id ? updated : current);
          setItems((current) => current.map((item) => item.id === updated.id ? updated : item));
        }
      }
      setItems((current) => {
        const merged = new Map<number, NotificationItem>();
        for (const item of page.items) merged.set(item.id, item);
        for (const item of current) if (!merged.has(item.id)) merged.set(item.id, item);
        return [...merged.values()].sort((a, b) => b.id - a.id);
      });
      setNext((current) => current ?? page.next_before_id);
      setError("");
    } catch (reason) {
      if (id === requestId.current && detail && reason instanceof ApiError && reason.status === 403) discardDenied(detail.id);
      if (id === requestId.current) setError(reason instanceof Error ? reason.message : "读取通知失败");
    } finally {
      if (id === requestId.current) setLoading(false);
    }
  }, [unreadOnly]);

  useEffect(() => {
    requestId.current += 1;
    selectedRequestId.current += 1;
    selectedRef.current = null;
    setActionPending(null);
    setItems([]);
    setNext(null);
    setSelected(null);
    setError("");
    void loadLatest(true);
  }, [unreadOnly, loadLatest]);

  useEffect(() => {
    if (revision > 0) void loadLatest(false);
  }, [revision, loadLatest]);

  async function loadOlder() {
    if (next === null || loadingOlder) return;
    const cursor = next;
    const filter = unreadOnly;
    const id = requestId.current;
    setLoadingOlder(true);
    try {
      const page = await listNotifications({ unread_only: filter, before_id: cursor });
      if (id !== requestId.current || filter !== filterRef.current) return;
      setItems((current) => {
        const merged = new Map(current.map((item) => [item.id, item]));
        for (const item of page.items) merged.set(item.id, item);
        return [...merged.values()].sort((a, b) => b.id - a.id);
      });
      setNext(page.next_before_id);
      setError("");
    } catch (reason) { if (id === requestId.current) setError(reason instanceof Error ? reason.message : "读取更早通知失败"); }
    finally { setLoadingOlder(false); }
  }

  async function open(notificationId: number) {
    const id = ++selectedRequestId.current;
    const preview = items.find((item) => item.id === notificationId);
    if (preview) setSelected(preview);
    setActionPending(notificationId);
    setError("");
    try {
      const detail = await getNotification(notificationId);
      if (id !== selectedRequestId.current) return;
      setSelected(detail);
      if (!detail.read_at) {
        const read = await markNotificationRead(notificationId);
        if (id !== selectedRequestId.current) return;
        setSelected(read);
        setItems((current) => unreadOnly ? current.filter((entry) => entry.id !== read.id) : current.map((entry) => entry.id === read.id ? read : entry));
        await onRefresh();
      }
    } catch (reason) {
      if (id !== selectedRequestId.current) return;
      if (reason instanceof ApiError && reason.status === 403) discardDenied(notificationId);
      setError(reason instanceof Error ? reason.message : "读取通知失败");
    }
    finally { if (id === selectedRequestId.current) setActionPending(null); }
  }

  async function retryNative(id: number) {
    const request = ++selectedRequestId.current;
    setActionPending(id); setError("");
    try {
      await retryNativeNotification(id);
      const detail = await getNotification(id);
      if (request !== selectedRequestId.current) return;
      setSelected(detail);
      setItems((current) => current.map((item) => item.id === id ? detail : item));
      await onRefresh();
    } catch (reason) {
      if (request !== selectedRequestId.current) return;
      if (reason instanceof ApiError && reason.status === 403) discardDenied(id);
      setError(reason instanceof Error ? reason.message : "重试原生通知失败");
    }
    finally { if (request === selectedRequestId.current) setActionPending(null); }
  }

  const permissionText: Record<Permission, string> = {
    unsupported: "当前环境不支持系统通知",
    default: "系统通知尚未启用",
    denied: "浏览器已拒绝通知权限，可在浏览器设置中更改",
    granted: "系统通知已启用",
  };
  const closeDetail = () => { selectedRequestId.current += 1; setSelected(null); setActionPending(null); };

  return <section className={`notification-workspace ${selected ? "notification-workspace--detail" : ""}`}>
    <header className="notification-workspace__header">
      <button className="menu-button" aria-label="打开导航" onClick={onOpenNavigation}>☰</button>
      <div><h1>通知中心</h1><p>{unreadCount} 条未读通知</p></div>
      <button type="button" onClick={() => void loadLatest(true)} disabled={loading} aria-label="刷新通知">{loading ? "正在刷新…" : "刷新"}</button>
      <button type="button" aria-pressed={unreadOnly} onClick={() => setUnreadOnly((value) => !value)}>{unreadOnly ? "显示全部" : "仅未读"}</button>
    </header>
    <aside className="notification-workspace__status" aria-label="通知状态">
      <span>{connectionError ? `通知连接中断：${connectionError}` : capabilities?.native_enabled ? "Windows 原生通知已启用；站内列表持续更新。" : permissionText[permission]}</span>
      {capabilities?.native_error && <span role="alert">原生通知配置错误：{capabilities.native_error}</span>}
      {(capabilities === undefined || (capabilities !== null && !capabilities.native_enabled)) && permission === "default" && <button type="button" onClick={onEnableSystemNotifications} disabled={permissionPending}>{permissionPending ? "正在请求权限…" : "启用系统通知"}</button>}
      {permissionError && <span role="alert">{permissionError}</span>}
      {connectionError && <button type="button" onClick={() => void loadLatest(true)}>重试读取</button>}
    </aside>
    <div className="notification-workspace__body">
      <div className="notification-workspace__list-pane" aria-label="通知列表">
        {error && <p className="notification-workspace__error" role="alert">{error}<button type="button" onClick={() => void loadLatest(true)}>重试</button></p>}
        {loading && !items.length && <p role="status">正在读取通知…</p>}
        {!loading && !items.length && !error && <p className="notification-workspace__empty">{unreadOnly ? "没有未读通知" : "暂无通知"}</p>}
        <ul className="notification-workspace__list">
          {items.map((item) => <li key={item.id} className={!item.read_at ? "is-unread" : ""}>
            <button type="button" aria-current={selected?.id === item.id ? "true" : undefined} onClick={() => void open(item.id)} disabled={actionPending === item.id}>
              <span className="notification-workspace__item-heading"><strong>{item.title}</strong><span>{item.read_at ? "已读" : "未读"}</span></span>
              <time dateTime={item.created_at}>{timeLabel(item.created_at)}</time>
              {item.kind === "followup" && item.superseded_at && <small>已被取代</small>}
              <span className="notification-workspace__summary">{formatNotificationBody(item.kind, item.body)}</span>
              {actionPending === item.id && <small role="status">正在打开…</small>}
            </button>
          </li>)}
        </ul>
        {next !== null && <button className="notification-workspace__older" type="button" onClick={() => void loadOlder()} disabled={loadingOlder}>{loadingOlder ? "正在加载…" : "加载更早通知"}</button>}
      </div>
      <article className="notification-workspace__detail" aria-label="通知详情">
        {selected ? <>
          <button className="notification-workspace__back" type="button" onClick={closeDetail}>返回通知列表</button>
          <h2>{selected.title}</h2><time dateTime={selected.created_at}>{timeLabel(selected.created_at)}</time><p className="notification-workspace__body-copy">{formatNotificationBody(selected.kind, selected.body)}</p>
          {actionPending === selected.id && <p role="status">正在读取详情…</p>}
          {selected.read_at && <p className="notification-workspace__read-status" role="status">已标记为已读</p>}
          {selected.kind === "recovery_summary" && <button className="notification-workspace__primary-action" type="button" onClick={() => onOpenSummary(selected.id)}>查看摘要事务</button>}
          {selected.kind === "followup" && <>
            <FollowupEvidence onNavigateWork={onNavigateWork} key={selected.id} message={selected} onOpen={(id) => void open(id)}
              revision={revision} onDenied={(id, reason) => { discardDenied(id); setError(reason.message); }} />
            {(selected.can_reply ?? selected.members.length > 0) && <button className="notification-workspace__primary-action" type="button"
              disabled={actionPending !== null} onClick={() => onReplyToFollowup(selected.id)}>
              {selected.basis_status === "unavailable" ? "在助理中询问原文" : "在助理中查看并回复"}
            </button>}
            {selected.basis_status !== "unavailable" && selected.members.map((member) =>
              <button key={member.task_id} type="button" onClick={() => onOpenTask(member.task_id)}>查看事务：{member.title_snapshot}</button>)}
          </>}
          {selected.kind === "background" && selected.background_job_id && <button className="notification-workspace__primary-action" type="button" onClick={() => onOpenBackground(selected.background_job_id!, selected.background_execution_id || null)}>查看后台执行</button>}
          {selected.kind === "background" && selected.background_execution_id && onHandleBackground && <button className="notification-workspace__primary-action" type="button" onClick={() => onHandleBackground(selected.background_execution_id!)}>在助理中处理</button>}
          {selected.kind === "reminder" && selected.members.length === 1 && <button className="notification-workspace__primary-action" type="button" onClick={() => onOpenTask(selected.members[0].task_id)}>查看事务：{selected.members[0].title_snapshot}</button>}
          {selected.kind !== "followup" && selected.members.length === 1 && <section className="notification-workspace__related"><h3>提醒事项</h3><p>{selected.members[0].missed ? "错过提醒" : "提醒"}{selected.members[0].overdue ? " · 当时逾期" : ""} · 当前状态：{taskStatus(selected.members[0].current_status)}</p></section>}
          {selected.kind !== "followup" && selected.members.length > 1 && <details className="notification-workspace__more-members"><summary>查看相关事务（{selected.members.length}）</summary><ul>{selected.members.map((member) => <li key={member.task_id}><button type="button" onClick={() => onOpenTask(member.task_id)}>{member.title_snapshot}</button><span>{member.missed ? "错过提醒" : "提醒"}{member.overdue ? " · 当时逾期" : ""} · 当前状态：{taskStatus(member.current_status)}</span></li>)}</ul></details>}
          {selected.deliveries.length > 0 && <details className="notification-workspace__deliveries"><summary>投递状态（{selected.deliveries.length}）</summary><ul>{selected.deliveries.map((entry) => <li key={entry.claim_id}><span>{entry.channel === "windows" ? "Windows 原生通知" : "浏览器通知"}</span><span>{entry.status === "accepted" ? "系统已接受" : entry.status === "failed" ? `投递失败：${entry.error}` : entry.status === "attempted" ? "结果未确认" : "已跳过"}</span>{entry.status === "attempted" && <small>不会自动重发。</small>}{entry.channel === "windows" && entry.status === "failed" && (selected.kind !== "followup" || (selected.basis_status === "available" && !selected.superseded_at && selected.can_reply)) && <button type="button" disabled={actionPending === selected.id} onClick={() => void retryNative(selected.id)}>手动重试</button>}</li>)}</ul></details>}
        </> : <p className="notification-workspace__placeholder">选择一条通知查看详情</p>}
      </article>
    </div>
  </section>;
}
