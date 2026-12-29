import { apiFetch } from "./desktop/transport";
import type { AssistantTurnPage, AssistantState, AssistantEpisode, AssistantPage, AssistantMessageRequest, AssistantTopic, AssistantTopicDetail, AssistantReadRecord, AssistantHistoryRead, AssistantHistorySearch, AssistantHistoryTarget, AssistantBatchStatus } from "./types";
import type {
  ErrorEnvelope, AwarenessEvent, AwarenessReport, GroupKind, WorkGroup, WorkRecord, WorkDetailMap, WorkPage, WorkFilter, WorkReceipt,
  SessionDetail,
  SessionSummary,
  StreamEvent,
  RunActivity,
  RuntimeSettings,
  SearchResults,
  WorkspaceOptions,
  CancelReceipt,
  PersonalTask, PersonalTaskDetail, PersonalTaskInput, PersonalTaskList, PersonalTaskQuery, PersonalTaskStatus,
  Reminder, ReminderRule, ReminderList, NotificationItem, NotificationList, NotificationChanges, NotificationDelivery,
  AssistantRunResults, AssistantProposalPreview,
  NotificationCapabilities, FollowupDetailResponse, FollowupContactPreferences, FollowupMessage, FollowupMessagesPage,
  FollowupSetRequest, FollowupFeedbackRequest, FollowupStopRequest, FollowupRetryRequest, FollowupPreferencesRequest,
  AssistantOperationResult, CalendarCheck, CalendarDecision, CalendarPreferences, CalendarRange, CalendarReceipt, CalendarReview, CalendarSlots,
  BackgroundCancelReceipt, BackgroundControlReceipt, BackgroundExecution, BackgroundExecutionPage, BackgroundJobDetail, BackgroundJobPage, BackgroundJobReceipt, BackgroundLifecycle,
} from "./types";

const API_ROOT = "/api/v1";

export function listBackgroundJobs(options: { lifecycle?: BackgroundLifecycle; task_id?: string; before_id?: string; limit?: number } = {}, signal?: AbortSignal): Promise<BackgroundJobPage> {
  const params = new URLSearchParams(Object.entries(options).filter(([, value]) => value !== undefined).map(([key, value]) => [key, String(value)]));
  return requestJson(`${API_ROOT}/background/jobs${params.size ? `?${params}` : ""}`, { signal });
}
export function getBackgroundJob(id: string, signal?: AbortSignal): Promise<BackgroundJobDetail> { return requestJson(`${API_ROOT}/background/jobs/${encodeURIComponent(id)}`, { signal }); }
export function listBackgroundExecutions(jobId: string, options: { before_id?: string; limit?: number } = {}, signal?: AbortSignal): Promise<BackgroundExecutionPage> {
  const params = new URLSearchParams(Object.entries(options).filter(([, value]) => value !== undefined).map(([key, value]) => [key, String(value)]));
  return requestJson(`${API_ROOT}/background/jobs/${encodeURIComponent(jobId)}/executions${params.size ? `?${params}` : ""}`, { signal });
}
export function getBackgroundExecution(id: string, signal?: AbortSignal): Promise<BackgroundExecution> { return requestJson(`${API_ROOT}/background/executions/${encodeURIComponent(id)}`, { signal }); }
export function updateBackgroundJob(id: string, expectedVersion: number, requestId: string, changes: { notification_mode: "each" | "silent" }): Promise<BackgroundJobReceipt> {
  return requestJson(`${API_ROOT}/background/jobs/${encodeURIComponent(id)}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ...changes, expected_version: expectedVersion, request_id: requestId }) });
}
export function stopBackgroundJob(id: string, expectedVersion: number, requestId: string): Promise<BackgroundJobReceipt> {
  return requestJson(`${API_ROOT}/background/jobs/${encodeURIComponent(id)}/stop`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ expected_version: expectedVersion, request_id: requestId }) });
}
export function archiveBackgroundJob(id: string, expectedVersion: number, requestId: string): Promise<BackgroundJobReceipt> {
  return requestJson(`${API_ROOT}/background/jobs/${encodeURIComponent(id)}/archive`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ expected_version: expectedVersion, request_id: requestId }) });
}
export function decideBackgroundApproval(id: string, approvalId: string, requestId: string, approved: boolean, targetVersion: string): Promise<BackgroundControlReceipt> {
  return requestJson(`${API_ROOT}/background/executions/${encodeURIComponent(id)}/approvals/${encodeURIComponent(approvalId)}`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ request_id: requestId, approved, target_version: targetVersion }),
  });
}
export function resumeBackgroundExecution(id: string, requestId: string, targetVersion: string): Promise<BackgroundControlReceipt> {
  return requestJson(`${API_ROOT}/background/executions/${encodeURIComponent(id)}/resume`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ request_id: requestId, target_version: targetVersion }),
  });
}
export function cancelBackgroundExecution(id: string, requestId: string): Promise<BackgroundCancelReceipt> {
  return requestJson(`${API_ROOT}/background/executions/${encodeURIComponent(id)}/cancel`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ request_id: requestId }) });
}
export function backgroundArtifactDownloadUrl(id: string): string { return `${API_ROOT}/background/artifacts/${encodeURIComponent(id)}/download`; }

export function listPersonalTasks(query: PersonalTaskQuery, signal?: AbortSignal): Promise<PersonalTaskList> {
  const params = Object.fromEntries(Object.entries(query).filter(([, value]) => value !== null).map(([key, value]) => [key, String(value)]));
  return requestJson(`${API_ROOT}/personal-tasks?${new URLSearchParams(params)}`, { signal });
}
export function getPersonalTask(id: string): Promise<PersonalTaskDetail> { return requestJson(`${API_ROOT}/personal-tasks/${encodeURIComponent(id)}`); }
export function createPersonalTask(input: PersonalTaskInput, reminders: ReminderRule[] = []): Promise<PersonalTask> { return requestJson(`${API_ROOT}/personal-tasks`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(reminders.length ? { ...input, reminders } : input) }); }
export function updatePersonalTask(id: string, input: PersonalTaskInput, expectedVersion: number): Promise<PersonalTask> { return requestJson(`${API_ROOT}/personal-tasks/${encodeURIComponent(id)}`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ...input, expected_version: expectedVersion }) }); }
export function changePersonalTaskStatus(id: string, status: PersonalTaskStatus, expectedVersion: number, operationId: string): Promise<PersonalTask> { return requestJson(`${API_ROOT}/personal-tasks/${encodeURIComponent(id)}/status`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ status, expected_version: expectedVersion, operation_id: operationId }) }); }
export async function deletePersonalTask(id: string, expectedVersion: number): Promise<void> { const response = await apiFetch(`${API_ROOT}/personal-tasks/${encodeURIComponent(id)}?${new URLSearchParams({ expected_version: String(expectedVersion) })}`, { method: "DELETE" }); if (!response.ok) throw await responseError(response); }

export function listTaskReminders(taskId: string): Promise<ReminderList> { return requestJson(`${API_ROOT}/personal-tasks/${encodeURIComponent(taskId)}/reminders`); }
export function createTaskReminder(taskId: string, rule: ReminderRule, taskVersion: number): Promise<Reminder> { return requestJson(`${API_ROOT}/personal-tasks/${encodeURIComponent(taskId)}/reminders`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ rule, expected_task_version: taskVersion }) }); }
export function updateTaskReminder(taskId: string, id: string, rule: ReminderRule, version: number, taskVersion: number): Promise<Reminder> { return requestJson(`${API_ROOT}/personal-tasks/${encodeURIComponent(taskId)}/reminders/${encodeURIComponent(id)}`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ rule, expected_version: version, expected_task_version: taskVersion }) }); }
export function changeTaskReminderStatus(taskId: string, id: string, action: "pause" | "resume" | "cancel", version: number, taskVersion: number): Promise<Reminder> { return requestJson(`${API_ROOT}/personal-tasks/${encodeURIComponent(taskId)}/reminders/${encodeURIComponent(id)}/status`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ action, expected_version: version, expected_task_version: taskVersion }) }); }
export function listNotifications(options: { unread_only?: boolean; before_id?: number; limit?: number } = {}, signal?: AbortSignal): Promise<NotificationList> { return requestJson(`${API_ROOT}/notifications?${new URLSearchParams(Object.entries(options).filter(([, value]) => value !== undefined).map(([key, value]) => [key, String(value)]))}`, { signal }); }
export function getNotificationChanges(afterId: number, signal?: AbortSignal): Promise<NotificationChanges> { return requestJson(`${API_ROOT}/notifications/changes?${new URLSearchParams({ after_id: String(afterId) })}`, { signal }); }
export function getNotification(id: number): Promise<NotificationItem> { return requestJson(`${API_ROOT}/notifications/${id}`); }
export function listPendingBackgroundNotifications(limit = 100, signal?: AbortSignal): Promise<{ items: NotificationItem[] }> { return requestJson(`${API_ROOT}/notifications/background-pending?${new URLSearchParams({ limit: String(limit) })}`, { signal }); }
export function listPendingFollowupNotifications(limit = 100, signal?: AbortSignal): Promise<{ items: { id: number; kind: "followup" }[] }> {
  return requestJson(`${API_ROOT}/notifications/followup-pending?limit=${limit}`, { signal });
}
export function verifyFollowupDelivery(id: number, claimId: string): Promise<{ can_deliver: boolean; item?: NotificationItem }> {
  return requestJson(`${API_ROOT}/notifications/${id}/deliveries/verify`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ claim_id: claimId }),
  });
}
export function getAwarenessReport(id: number, signal?: AbortSignal): Promise<AwarenessReport> {
  return requestJson(`${API_ROOT}/awareness/reports/${id}`, { signal });
}
export function getAwarenessEvent(id: string, signal?: AbortSignal): Promise<AwarenessEvent> {
  return requestJson(`${API_ROOT}/awareness/events/${encodeURIComponent(id)}`, { signal });
}
export function getNotificationCapabilities(): Promise<NotificationCapabilities> { return requestJson(`${API_ROOT}/notifications/capabilities`); }
export function retryNativeNotification(id: number): Promise<NotificationDelivery> { return requestJson(`${API_ROOT}/notifications/${id}/retry-native`, { method: "POST" }); }
export function markNotificationRead(id: number): Promise<NotificationItem> { return requestJson(`${API_ROOT}/notifications/${id}/read`, { method: "POST" }); }
export function claimNotificationDelivery(id: number): Promise<NotificationDelivery | null> { return requestJson(`${API_ROOT}/notifications/${id}/deliveries/claim`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ channel: "browser" }) }); }
export function reportNotificationDelivery(id: number, claimId: string, status: "accepted" | "failed", error: string | null): Promise<NotificationDelivery> { return requestJson(`${API_ROOT}/notifications/${id}/deliveries/report`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ claim_id: claimId, status, error }) }); }

export function getTaskFollowup(taskId: string): Promise<FollowupDetailResponse> { return requestJson(`${API_ROOT}/personal-tasks/${encodeURIComponent(taskId)}/followup`); }
export function setTaskFollowup(taskId: string, input: FollowupSetRequest): Promise<AssistantOperationResult> { return requestJson(`${API_ROOT}/personal-tasks/${encodeURIComponent(taskId)}/followup`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(input) }); }
export function recordTaskFollowupFeedback(taskId: string, input: FollowupFeedbackRequest): Promise<AssistantOperationResult> { return requestJson(`${API_ROOT}/personal-tasks/${encodeURIComponent(taskId)}/followup/feedback`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(input) }); }
export function stopTaskFollowup(taskId: string, input: FollowupStopRequest): Promise<AssistantOperationResult> { return requestJson(`${API_ROOT}/personal-tasks/${encodeURIComponent(taskId)}/followup/stop`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(input) }); }
export function retryTaskFollowup(taskId: string, input: FollowupRetryRequest): Promise<AssistantOperationResult> { return requestJson(`${API_ROOT}/personal-tasks/${encodeURIComponent(taskId)}/followup/retry`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(input) }); }
export function getAssistantContactPreferences(): Promise<{ preferences: FollowupContactPreferences }> { return requestJson(`${API_ROOT}/assistant/contact-preferences`); }
export function updateAssistantContactPreferences(input: FollowupPreferencesRequest): Promise<AssistantOperationResult> { return requestJson(`${API_ROOT}/assistant/contact-preferences`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(input) }); }
export function listAssistantFollowupMessages(options: { after_id?: number; before_id?: number; limit?: number } = {}, signal?: AbortSignal): Promise<FollowupMessagesPage> {
  const params = new URLSearchParams(Object.entries(options).filter(([, value]) => value !== undefined).map(([key, value]) => [key, String(value)]));
  const query = params.toString();
  return requestJson(`${API_ROOT}/assistant/followup-messages${query ? `?${query}` : ""}`, { signal });
}
export function getAssistantFollowupMessage(id: number): Promise<FollowupMessage> { return requestJson(`${API_ROOT}/assistant/followup-messages/${id}`); }

const calendarRoot = `${API_ROOT}/calendar`;
function calendarWrite<T>(path: string, body: unknown, method = "POST"): Promise<T> {
  return requestJson(`${calendarRoot}/${path}`, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
}

export function getCalendar(from: string, until: string, includeEnded: boolean, signal: AbortSignal): Promise<CalendarRange> {
  return requestJson(`${calendarRoot}?${new URLSearchParams({ from, until, include_ended: String(includeEnded) })}`, { signal });
}
export function getCalendarSlots(from: string, until: string, duration_minutes?: number): Promise<CalendarSlots> {
  return calendarWrite("freebusy", { from, until, duration_minutes });
}
export function checkCalendarTask(input: Omit<PersonalTaskInput, "operation_id">, base: PersonalTask | null): Promise<CalendarCheck> {
  const fields = { title: input.title, planning: input.planning, deadline: input.deadline?.value ?? null };
  const change = base
    ? { action: "update", task_id: base.id, expected_version: base.version, patch: fields }
    : { action: "create", row: 1, ...fields };
  return calendarWrite("check", { changes: [change], constraints: input.constraints });
}
export function getCalendarPreferences(): Promise<CalendarPreferences> { return requestJson(`${calendarRoot}/preferences`); }
export function updateCalendarPreferences({ version, timezone, windows }: CalendarPreferences, operation_id: string): Promise<CalendarPreferences> {
  return calendarWrite("preferences", { expected_version: version, timezone, windows, operation_id }, "PUT");
}
export function listCalendarReviews(origin: "web" | "tool"): Promise<{ items: CalendarReview[] }> {
  return requestJson(`${calendarRoot}/reviews?origin=${origin}`);
}
export function getCalendarReview(id: string): Promise<CalendarReview> { return requestJson(`${calendarRoot}/reviews/${encodeURIComponent(id)}`); }
export function presentCalendarReview({ request_id, version, display_digest }: CalendarReview, operation_id: string): Promise<{ presented: boolean }> {
  return calendarWrite(`reviews/${encodeURIComponent(request_id)}/presented`, { version, display_digest, operation_id });
}
export function resolveCalendarReview({ request_id, version, display_digest }: CalendarReview, decision: CalendarDecision, operation_id: string): Promise<AssistantOperationResult> {
  return calendarWrite("resolve", { request_id, expected_version: version, display_digest, decision, operation_id });
}
export function reselectCalendarTime(review: CalendarReview, start: string, key: string): Promise<AssistantOperationResult | PersonalTask> {
  const create = review.reselect === "tasks.create", feedback = review.reselect === "followups.feedback";
  const task_id = create ? null : review.changes[0].task_id;
  if (!review.reselect || review.origin !== "web" || (!create && !task_id)) throw new Error("请从当前事项的原入口改选。");
  const path = task_id ? "/" + encodeURIComponent(task_id) : "";
  return requestJson(`${API_ROOT}/personal-tasks${path}${feedback ? "/followup/feedback" : ""}`, {
    method: create || feedback ? "POST" : "PUT", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ task_id, review_id: review.request_id, review_version: review.version,
      display_digest: review.display_digest, start: { kind: "datetime", value: start },
      ...(feedback ? { request_id: key } : { operation_id: key }) }),
  });
}
export function listCalendarReceipts(): Promise<{ items: CalendarReceipt[] }> { return requestJson(`${calendarRoot}/receipts`); }
export function getCalendarReceipt(id: string, origin: "web" | "tool" = "web"): Promise<CalendarReceipt> {
  return requestJson(`${calendarRoot}/receipts/${encodeURIComponent(id)}${origin === "tool" ? "?origin=tool" : ""}`);
}
export function undoCalendarReceipt(id: string, operation_id: string): Promise<AssistantOperationResult> {
  return calendarWrite(`receipts/${encodeURIComponent(id)}/undo`, { operation_id });
}

export class ApiError extends Error {
  readonly code: string;
  readonly status: number;
  readonly retryable: boolean;

  constructor(message: string, code: string, status: number, retryable = false, readonly details?: unknown) {
    super(message);
    this.name = "ApiError";
    this.code = code;
    this.status = status;
    this.retryable = retryable;
  }
}

export async function requestJson<T>(
  input: string,
  init?: RequestInit,
): Promise<T> {
  const response = await apiFetch(input, init);
  if (!response.ok) {
    throw await responseError(response);
  }
  return (await response.json()) as T;
}

async function responseError(response: Response): Promise<ApiError> {
  try {
    const payload = (await response.json()) as ErrorEnvelope;
    return new ApiError(
      payload.error.message,
      payload.error.code,
      response.status,
      payload.error.retryable === true,
      payload.error.details,
    );
  } catch {
    return new ApiError(`服务器返回 HTTP ${response.status}，请查看运行状态`, "http_error", response.status);
  }
}

export function listSessions(): Promise<SessionSummary[]> {
  return requestJson<SessionSummary[]>(`${API_ROOT}/sessions`);
}

export function getSession(sessionId: string): Promise<SessionDetail> {
  return requestJson<SessionDetail>(`${API_ROOT}/sessions/${sessionId}`);
}

export function getAssistantResults(runId: string): Promise<AssistantRunResults> {
  return requestJson<AssistantRunResults>(`${API_ROOT}/assistant/results?${new URLSearchParams({ run_id: runId })}`);
}

export function getAssistantProposal(requestId: string, version: number, hash: string): Promise<AssistantProposalPreview> {
  const query = new URLSearchParams({ version: String(version), hash });
  return requestJson<AssistantProposalPreview>(`${API_ROOT}/assistant/requests/${encodeURIComponent(requestId)}/proposal?${query}`);
}

export function switchSessionModel(sessionId: string, model: string): Promise<SessionSummary> {
  return requestJson<SessionSummary>(`${API_ROOT}/sessions/${sessionId}/model`, {
    method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ model }),
  });
}

export async function deleteSession(sessionId: string): Promise<void> {
  const response = await apiFetch(`${API_ROOT}/sessions/${sessionId}`, { method: "DELETE" });
  if (!response.ok) throw await responseError(response);
}

export function searchSessions(query: string, signal?: AbortSignal): Promise<SearchResults> {
  return requestJson<SearchResults>(`${API_ROOT}/sessions/search?${new URLSearchParams({ q: query, archived: "all", limit: "30" })}`, { signal });
}

export function updateSession(
  sessionId: string,
  changes: { title?: string; archived?: boolean },
): Promise<SessionSummary> {
  return requestJson<SessionSummary>(`${API_ROOT}/sessions/${sessionId}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(changes),
  });
}

export function getWorkspaceOptions(): Promise<WorkspaceOptions> {
  return requestJson<WorkspaceOptions>(`${API_ROOT}/options`);
}

export function getRuntimeSettings(): Promise<RuntimeSettings> {
  return requestJson<RuntimeSettings>(`${API_ROOT}/settings`);
}

export function toggleTool(name: string, enabled: boolean): Promise<RuntimeSettings> {
  return requestJson<RuntimeSettings>(`${API_ROOT}/settings/tools/${encodeURIComponent(name)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ enabled }),
  });
}

export function toggleSkill(name: string, enabled: boolean): Promise<RuntimeSettings> {
  return requestJson<RuntimeSettings>(`${API_ROOT}/settings/skills/${encodeURIComponent(name)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ enabled }),
  });
}

export function reconnectMcp(): Promise<RuntimeSettings> {
  return requestJson<RuntimeSettings>(`${API_ROOT}/settings/mcp/reconnect`, { method: "POST" });
}

export function createSession(options?: {
  agent_id?: string;
  model?: string;
  title?: string;
}): Promise<SessionSummary> {
  return requestJson<SessionSummary>(`${API_ROOT}/sessions`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ title: "新对话", ...options }),
  });
}

export async function getRunActivity(
  sessionId: string,
  runId?: string,
): Promise<RunActivity | null> {
  const query = runId ? `?run_id=${encodeURIComponent(runId)}` : "";
  const activity = await requestJson<RunActivity | null>(
    `${API_ROOT}/sessions/${sessionId}/activity${query}`,
  );
  if (activity === null) return null;
  return validateRunActivity(activity);
}

function validateRunActivity(activity: RunActivity): RunActivity {
  if (!isRecord(activity) || !Array.isArray(activity.tools) || typeof activity.run_id !== "string" || !activity.run_id
    || !["running", "completed", "failed", "cancelled", "abandoned", "waiting_approval", "waiting_delegation", "recoverable", "cancelling"].includes(activity.status)) {
    throw new ApiError("运行状态数据格式无效", "invalid_activity", 200);
  }
  if (activity.approval_call_id !== undefined && activity.approval_call_id !== null && typeof activity.approval_call_id !== "string") throw new ApiError("审批关联数据格式无效", "invalid_activity", 200);
  if ((activity.control_revision !== undefined && (!Number.isSafeInteger(activity.control_revision) || activity.control_revision < 0))
    || (activity.generation !== undefined && typeof activity.generation !== "string")
    || (activity.committing !== undefined && typeof activity.committing !== "boolean")) throw new ApiError("运行控制游标格式无效", "invalid_activity", 200);
  const cancellation = activity.cancellation;
  if (cancellation !== undefined && cancellation !== null && (!isRecord(cancellation) || !["requested", "draining", "blocked", "settled"].includes(cancellation.phase)
    || !["local_only", "remote_unknown"].includes(cancellation.effect) || typeof cancellation.request_id !== "string"
    || typeof cancellation.requested_at !== "string" || !Number.isSafeInteger(cancellation.pending_operation_count) || cancellation.pending_operation_count < 0
    || !Number.isSafeInteger(cancellation.pending_child_count) || cancellation.pending_child_count < 0
    || (cancellation.diagnostic !== null && typeof cancellation.diagnostic !== "string"))) throw new ApiError("取消进度格式无效", "invalid_activity", 200);
  if ((activity.event_sequence !== undefined && (!Number.isSafeInteger(activity.event_sequence) || activity.event_sequence < 0)) || (activity.steps !== undefined && (!Array.isArray(activity.steps) || !activity.steps.every((step) =>
    isRecord(step) && typeof step.id === "string" && Boolean(step.id) && Number.isInteger(step.sequence) && step.sequence >= 0 &&
    ["model", "tool"].includes(step.kind) && ["running", "completed", "failed", "cancelled", "approval_required", "interrupted", "uncertain"].includes(step.status) &&
    typeof step.started_at === "string" && typeof step.completed_at === "string" && (step.call_id === null || typeof step.call_id === "string")
  )))) throw new ApiError("运行步骤数据格式无效", "invalid_activity", 200);
  return activity;
}

export async function abandonRun(sessionId: string, runId: string): Promise<RunActivity> {
  return validateRunActivity(await requestJson<RunActivity>(`${API_ROOT}/sessions/${sessionId}/runs/${runId}/abandon`, { method: "POST" }));
}

export async function cancelSession(sessionId: string, runId: string): Promise<CancelReceipt> {
  return await requestJson<CancelReceipt>(
    `${API_ROOT}/sessions/${sessionId}/cancel`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ run_id: runId, reason: "用户点击停止" }),
    },
  );
}

export async function watchRunActivity(sessionId: string | null, runId: string,
  onActivity: (activity: RunActivity) => void, signal: AbortSignal, cursor?: string): Promise<void> {
  const path = sessionId === null
    ? `${API_ROOT}/runs/${encodeURIComponent(runId)}/events`
    : `${API_ROOT}/sessions/${sessionId}/runs/${encodeURIComponent(runId)}/events`;
  await streamRequest(path, {
    headers: cursor ? { "Last-Event-ID": cursor } : {},
  }, (event) => {
    if (event.event !== "run.snapshot") return;
    const activity = validateRunActivity(event.data as unknown as RunActivity);
    if (activity.run_id !== runId || !activity.generation || !Number.isInteger(activity.control_revision)
      || event.id !== `e${activity.event_sequence}-c${activity.control_revision}`) throw new ApiError("运行观察快照格式无效", "invalid_activity", 200);
    onActivity(activity);
  }, signal);
}

export async function submitMessage(
  sessionId: string,
  content: string,
  onEvent: (event: StreamEvent) => void,
  signal: AbortSignal,
  replyToNotificationId?: number,
): Promise<void> {
  await streamRequest(`${API_ROOT}/sessions/${sessionId}/messages`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ content, ...(replyToNotificationId === undefined ? {} : { reply_to_notification_id: replyToNotificationId }) }),
  }, onEvent, signal);
}

export async function resolveApproval(
  approvalId: string,
  approved: boolean,
  onEvent: (event: StreamEvent) => void,
  signal: AbortSignal,
): Promise<void> {
  await streamRequest(`${API_ROOT}/approvals/${approvalId}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ approved }),
  }, onEvent, signal);
}

export async function resumeDelegation(
  childRunId: string,
  onEvent: (event: StreamEvent) => void,
  signal: AbortSignal,
): Promise<void> {
  await streamRequest(`${API_ROOT}/delegations/${childRunId}/resume`, {
    method: "POST",
  }, onEvent, signal);
}

export async function resumeRun(
  runId: string,
  onEvent: (event: StreamEvent) => void,
  signal: AbortSignal,
): Promise<void> {
  await streamRequest(`${API_ROOT}/runs/${runId}/resume`, {
    method: "POST",
  }, onEvent, signal);
}

async function streamRequest(
  url: string,
  init: RequestInit,
  onEvent: (event: StreamEvent) => void,
  signal: AbortSignal,
): Promise<void> {
  const response = await apiFetch(url, { ...init, signal });
  if (!response.ok) {
    throw await responseError(response);
  }
  if (response.headers.get("Content-Type")?.split(";")[0].trim().toLowerCase() !== "text/event-stream") {
    throw new ApiError("服务器未返回正确的消息流，结果待确认", "invalid_stream_type", response.status);
  }
  if (response.body === null) {
    throw new ApiError("服务器未返回消息流", "missing_stream", response.status);
  }
  await readEventStream(response.body, onEvent);
}

export async function readEventStream(
  stream: ReadableStream<Uint8Array>,
  onEvent: (event: StreamEvent) => void,
): Promise<void> {
  const reader = stream.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  let finished = false;
  try {
  while (true) {
    const { done, value } = await reader.read();
    buffer += decoder.decode(value, { stream: !done });
    buffer = buffer.replaceAll("\r\n", "\n");
    let separator = buffer.indexOf("\n\n");
    while (separator >= 0) {
      const block = buffer.slice(0, separator);
      buffer = buffer.slice(separator + 2);
      const event = parseEventBlock(block);
      if (event !== null) {
        onEvent(event);
      }
      separator = buffer.indexOf("\n\n");
    }
    if (done) {
      finished = true;
      return;
    }
  }
  } finally {
    if (!finished) { try { await reader.cancel(); } catch { /* 断连后的流可能已取消。 */ } }
    reader.releaseLock();
  }
}

function parseEventBlock(block: string): StreamEvent | null {
  let eventName = "message";
  let id: string | undefined;
  const dataLines: string[] = [];

  for (const line of block.split("\n")) {
    if (line.startsWith("event:")) {
      eventName = line.slice(6).trim();
    } else if (line.startsWith("id:")) {
      id = line.slice(3).trimStart();
    } else if (line.startsWith("data:")) {
      dataLines.push(line.slice(5).trimStart());
    }
  }
  if (dataLines.length === 0) {
    return null;
  }
  const parsed: unknown = JSON.parse(dataLines.join("\n"));
  if (!isRecord(parsed)) {
    throw new ApiError("消息流数据格式无效", "invalid_stream", 200);
  }
  return { event: eventName, data: parsed, ...(id === undefined ? {} : { id }) };
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}


export function getAssistantState(): Promise<AssistantState> { return requestJson(`${API_ROOT}/assistant/state`); }
export interface MediaItem {
  id: string | null; name: string; revision: number; deleted: boolean;
  turns: { question: string; answer: string }[]; notice: string;
}
export interface MediaOptions { model: string; vision_models: string[]; transcription_model: string | null; file_extensions: string[] }
export interface MediaQuestion {
  expected_model: string; question: string; temporary: boolean;
  file?: { name: string; data: string }; history?: MediaItem["turns"];
  id?: string; revision?: number; reread?: boolean; page?: number;
}

function mediaUrl(owner: string, path: string) {
  return `${API_ROOT}/media/${path}?${new URLSearchParams({ owner })}`;
}
const mediaInit = { cache: "no-store", redirect: "error" } as const;
export function mediaOptions(owner: string, signal: AbortSignal): Promise<MediaOptions> {
  return requestJson(mediaUrl(owner, "options"), { ...mediaInit, signal });
}
export function transcribeMedia(recording: Blob, model: string, signal: AbortSignal): Promise<{ text: string }> {
  const query = new URLSearchParams({ expected_model: model });
  return requestJson(`${API_ROOT}/media/transcribe?${query}`, {
    ...mediaInit, method: "POST", headers: { "Content-Type": recording.type }, body: recording, signal,
  });
}
export function listMedia(owner: string, signal: AbortSignal): Promise<{ items: MediaItem[] }> {
  return requestJson(mediaUrl(owner, "items"), { ...mediaInit, signal });
}
export function askMedia(owner: string, question: MediaQuestion, signal: AbortSignal): Promise<MediaItem> {
  return requestJson(mediaUrl(owner, "ask"), {
    ...mediaInit, signal, method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(question),
  });
}
function mediaFileUrl(owner: string, id: string) {
  return mediaUrl(owner, `items/${encodeURIComponent(id)}/file`);
}
export async function downloadMedia(owner: string, id: string, signal: AbortSignal) {
  const response = await apiFetch(mediaFileUrl(owner, id), { ...mediaInit, signal });
  if (!response.ok) throw await responseError(response);
  return response.blob();
}
export async function deleteMedia(owner: string, id: string, fileOnly: boolean, signal: AbortSignal) {
  const url = fileOnly ? mediaFileUrl(owner, id) : mediaUrl(owner, `items/${encodeURIComponent(id)}`);
  const response = await apiFetch(url, { ...mediaInit, signal, method: "DELETE" });
  if (!response.ok) throw await responseError(response);
}
export function getAssistantEpisodes(before?: string): Promise<AssistantPage<AssistantEpisode>> { return requestJson(`${API_ROOT}/assistant/episodes?${new URLSearchParams({ limit: "20", ...(before ? { before } : {}) })}`); }
export function getAssistantTurns(id: string, beforeSeq?: number): Promise<AssistantTurnPage> { return requestJson(`${API_ROOT}/assistant/episodes/${encodeURIComponent(id)}/turns?${new URLSearchParams({ limit: "30", ...(beforeSeq ? { before_seq: String(beforeSeq) } : {}) })}`); }
export function getAssistantTopics(query = "", cursor?: string): Promise<AssistantPage<AssistantTopic>> { return requestJson(`${API_ROOT}/assistant/topics?${new URLSearchParams({ query, limit: "20", ...(cursor ? { cursor } : {}) })}`); }
export function getAssistantTopic(id: string): Promise<AssistantTopicDetail> { return requestJson(`${API_ROOT}/assistant/topics/${encodeURIComponent(id)}`); }
export function getAssistantTopicSources(id: string, cursor?: string): Promise<AssistantPage<AssistantReadRecord>> { return requestJson(`${API_ROOT}/assistant/topics/${encodeURIComponent(id)}/sources?${new URLSearchParams({ limit: "30", ...(cursor ? { cursor } : {}) })}`); }
export function readAssistantHistory(target: AssistantHistoryTarget, cursor: string | null = null): Promise<AssistantHistoryRead> { return requestJson(`${API_ROOT}/assistant/history/read`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ target, cursor, max_tokens: 4096 }) }); }
export function searchAssistantHistory(query: string, after: string | null = null, before: string | null = null): Promise<AssistantHistorySearch> { return requestJson(`${API_ROOT}/assistant/history/search`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ query, after, before, limit: 8 }) }); }
export function updateAssistantModel(model_id: string): Promise<{ model_id: string }> { return requestJson(`${API_ROOT}/assistant/settings`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ model_id }) }); }
export function submitAssistantMessage(request: AssistantMessageRequest, onEvent: (event: StreamEvent) => void, signal: AbortSignal): Promise<void> { return streamRequest(`${API_ROOT}/assistant/messages`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(request) }, onEvent, signal); }
export async function getAssistantRunActivity(runId: string): Promise<RunActivity> {
  const activity = validateRunActivity(await requestJson<RunActivity>(`${API_ROOT}/runs/${encodeURIComponent(runId)}/activity`));
  if (activity.run_id !== runId) throw new ApiError("运行状态与目标不一致", "invalid_activity", 200);
  return activity;
}
export function cancelAssistantRun(runId: string): Promise<CancelReceipt> { return requestJson(`${API_ROOT}/assistant/runs/${encodeURIComponent(runId)}/cancel`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ reason: "用户点击停止" }) }); }
export async function abandonAssistantRun(runId: string): Promise<RunActivity> { return validateRunActivity(await requestJson<RunActivity>(`${API_ROOT}/assistant/runs/${encodeURIComponent(runId)}/abandon`, { method: "POST" })); }
export function getAssistantBatch(id: string): Promise<AssistantBatchStatus> { return requestJson(`${API_ROOT}/assistant/history/batches/${encodeURIComponent(id)}`); }
export function retryAssistantBatch(id: string): Promise<AssistantBatchStatus> { return requestJson(`${API_ROOT}/assistant/history/batches/${encodeURIComponent(id)}/retry`, { method: "POST" }); }
export function retryAssistantTurnIndex(id: string): Promise<{ id: string; fragment_state: string }> { return requestJson(`${API_ROOT}/assistant/history/turns/${encodeURIComponent(id)}/retry-index`, { method: "POST" }); }
export function retryAssistantTopicIndex(id: string): Promise<{ topic_id: string; pending: boolean }> { return requestJson(`${API_ROOT}/assistant/history/topics/${encodeURIComponent(id)}/retry-index`, { method: "POST" }); }

function workQuery(filter: WorkFilter, cursor?: string) {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(filter)) {
    if (value !== undefined && value !== "" && value !== false) params.set(key, String(value));
  }
  if (cursor) params.set("cursor", cursor);
  return params.toString();
}
export function listWork(filter: WorkFilter, cursor?: string, signal?: AbortSignal): Promise<WorkPage<WorkGroup>> {
  return requestJson(`${API_ROOT}/awareness/work?${workQuery(filter, cursor)}`, { signal });
}
export function listWorkHistory(kind: GroupKind, id: string, filter: WorkFilter, cursor?: string, signal?: AbortSignal): Promise<WorkPage<WorkRecord>> {
  return requestJson(`${API_ROOT}/awareness/work/${kind}/${encodeURIComponent(id)}/history?${workQuery(filter, cursor)}`, { signal });
}
export function listTaskAttentions(taskId: string, cursor?: string, signal?: AbortSignal): Promise<WorkPage<WorkDetailMap["attentions"]>> {
  return requestJson(`${API_ROOT}/awareness/attentions?${workQuery({ task_id: taskId }, cursor)}`, { signal });
}
export function getWorkDetail<K extends keyof WorkDetailMap>(kind: K, id: string, signal?: AbortSignal): Promise<WorkDetailMap[K]> {
  return requestJson(`${API_ROOT}/awareness/${kind}/${encodeURIComponent(id)}`, { signal });
}
export function changeWork(kind: "sources" | "attentions" | "checks", id: string, action: "retry" | "stop" | "close",
  expected: number, requestId: string): Promise<WorkReceipt> {
  return requestJson(`${API_ROOT}/awareness/${kind}/${encodeURIComponent(id)}/${action}`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ request_id: requestId, [kind === "checks" ? "expected_attempt" : "expected_version"]: expected }),
  });
}

export function getWork(key: import("./types").WorkKey, signal?: AbortSignal): Promise<import("./types").WorkDetail> {
  return requestJson(`${API_ROOT}/background/work/${key.kind}/${encodeURIComponent(key.target)}`, { signal });
}

export function controlWork(body: import("./types").WorkKey & {
  action: "take" | "progress" | "return" | "verify"; request_id: string; version: number;
  progress_version: number; done: string[]; retain: string[]; remaining: string[]; note: string;
}): Promise<{ current: import("./types").WorkDetail }> {
  return requestJson(`${API_ROOT}/background/work/control`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
}
