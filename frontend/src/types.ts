export type MessageRole = "user" | "assistant";

export type PersonalTaskStatus = "pending" | "in_progress" | "completed" | "cancelled";
export type PersonalTaskFilter = "active" | "all" | "completed" | "cancelled";
export type TaskDeadline = { kind: "date"; value: string } | { kind: "datetime"; value: string };
export type PersonalTaskKind = "task" | "event";
export interface PersonalTaskPlanning { kind: PersonalTaskKind; event_time: TaskDeadline | null; scheduled_time: TaskDeadline | null; end_time?: TaskDeadline | null; busy?: boolean; estimated?: boolean; time_text: string; related_task_id: string | null; }
export interface ReminderChange { reminder_id: string; action: "rescheduled" | "paused" | "cancelled"; reason: string | null; next_fire_at: string | null; version: number; }
export interface ReminderSummary { active_count: number; next_fire_at: string | null; }
export interface PersonalTask { id: string; title: string; description: string; status: PersonalTaskStatus; deadline: TaskDeadline | null; planning: PersonalTaskPlanning; created_at: string; updated_at: string; completed_at: string | null; version: number; is_overdue: boolean; reminder_changes?: ReminderChange[]; receipt_id?: string | null; impacts?: string[]; }
export interface PersonalTaskDetail extends PersonalTask { reminders: Reminder[]; }
export interface PersonalTaskListItem extends PersonalTask { reminder_summary: ReminderSummary; }
export interface PersonalTaskList { items: PersonalTaskListItem[]; timezone: string; as_of: string; total: number; offset: number; limit: number; has_more: boolean; }
export type PlanFilter = "all" | "unscheduled" | "scheduled" | "ended";
export interface PersonalTaskQuery { filter: PersonalTaskFilter; plan_filter: PlanFilter; keyword: string; deadline_from: string | null; deadline_until: string | null; overdue_only: boolean; offset: number; limit: number; }
export interface CalendarReviewRef { review_id?: string; review_version?: number; }
export interface PersonalTaskInput extends CalendarReviewRef { operation_id: string; constraints?: CalendarSearch; change_origin?: "reported"; title: string; description: string; deadline: TaskDeadline | null; planning?: PersonalTaskPlanning; }
export type ReminderRule = { kind: "at"; at: string } | { kind: "before_deadline"; offset_minutes: number } | { kind: "before_event" | "before_scheduled"; offset_minutes: number } | { kind: "before_date"; days_before: number; local_time: string } | { kind: "daily"; local_time: string } | { kind: "weekly"; weekdays: number[]; local_time: string } | { kind: "monthly"; day: number; local_time: string } | { kind: "yearly"; month: number; day: number; local_time: string };
export interface Reminder { id: string; task_id: string; rule: ReminderRule; timezone: string; status: string; reason: string | null; next_fire_at: string | null; version: number; created_at: string; updated_at: string; }
export interface ReminderList { items: Reminder[]; timezone: string; scheduler_enabled: boolean; last_scan_at: string | null; scan_lag_seconds: number | null; }
export interface NotificationMember { task_id: string; title_snapshot: string; missed: boolean; overdue: boolean; current_status: string | null; current_is_overdue: boolean | null; }
export interface NotificationDelivery { notification_id: number; channel: string; claim_id: string; status: "attempted" | "accepted" | "failed" | "skipped"; attempted_at: string; reported_at: string | null; error: string | null; attempt_count?: number; }
export interface NotificationItem extends FollowupReference { id: number; kind: "reminder" | "recovery_summary" | "followup" | "background"; occurrence_id: string | null; created_at: string; read_at: string | null; title: string; body: string; members: NotificationMember[]; deliveries: NotificationDelivery[]; followup_check_id?: string | null; contact_keys?: Array<[string, string]>; superseded_at?: string | null; background_job_id?: string | null; background_execution_id?: string | null; deliver_after?: string | null; }
export interface NotificationList { items: NotificationItem[]; next_before_id: number | null; unread_count: number; watermark: number; }
export interface NotificationChanges { items: NotificationItem[]; next_after_id: number; has_more: boolean; unread_count: number; watermark: number; }
export interface NotificationCapabilities { system_channel: "windows" | "browser"; native_enabled: boolean; native_error: string | null; }

export type FollowupNodeKind = "progress" | "planned_result" | "deadline_risk" | "deadline_result" | "user_time" | "review";
export interface FollowupSource { kind: "assistant_input" | "web_input" | "task_change"; recorded_at: string; session_id: string | null; input_message_id: string | null; run_id: string | null; request_id: string | null; task_version: number | null; }
export interface FollowupCheckpoint { id: string; kind: FollowupNodeKind; at: string; purpose: string; basis_ref: string; explicit_time: boolean; }
export interface FollowupTaskSnapshot { id: string; title: string; description: string; status: PersonalTaskStatus; deadline_kind: "date" | "datetime" | null; deadline: string | null; event_time_kind: "date" | "datetime" | null; event_time: string | null; scheduled_time_kind: "date" | "datetime" | null; scheduled_time: string | null; time_text: string; version: number; }
export interface FollowupProgress { id: string; sequence: number; summary: string; blocker: string | null; report: "updated" | "not_done" | "completed" | "cancelled"; source: FollowupSource; quote: string; created_at: string; operation_key: string; }
export interface FollowupNextContact { at: string; purpose: string; }
export interface FollowupArrangement { status: "active" | "stopped"; stop_reason: "user_stopped" | "task_ended" | null; agreement: string; source: FollowupSource; waiting: "checkpoint" | "user" | "none"; checkpoints: FollowupCheckpoint[]; next_check_at: string | null; contact_after: string | null; min_contact_interval_minutes: number | null; consecutive_not_done: number; version: number; mode: "explicit" | "observed"; discovery_basis: string | null; next_action_reason: string | null; review_basis: string | null; review_count: number; next_contact: FollowupNextContact | null; }
export interface FollowupContact { notification_id: number; created_at: string; title: string; body: string; contact_keys: Array<[FollowupNodeKind, string]>; read_at: string | null; }
export interface FollowupDetail { task: FollowupTaskSnapshot; progress: FollowupProgress | null; arrangement: FollowupArrangement | null; recent_contacts: FollowupContact[]; recent_error: [string, string] | null; }
export interface FollowupDetailResponse { followup: FollowupDetail | null; }
export interface FollowupContactPreferences { window_start: string; window_end: string; version: number; }
export interface FollowupReference {
  check_id?: string | null;
  strategy?: "task" | "awareness" | null;
  purpose?: "question" | "report" | "correction" | null;
  attention_ids?: string[];
  event_ids?: string[];
  basis_status?: "available" | "unavailable" | null;
  superseded_by_id?: number | null;
  can_reply?: boolean;
  deliver_after?: string | null;
}
export interface AwarenessConclusion {
  check_id: string; summary: string | null; relation_kind: string | null;
  event_id: string | null; notification_id: number | null; created_at: string;
}
export interface AwarenessEvent {
  id: string; source_id: string; observed_at: string; occurred_at: string | null;
  fields: { title?: string; text?: string; occurred_at?: string; url?: string };
  status: string; previous_event_id: string | null; revision: string | number;
  check_id: string | null; notification_id: number | null; current: AwarenessConclusion | null;
}
export interface AwarenessReport extends FollowupReference {
  exploration?: { quote: string; title: string; url: string; observed_at: string; excerpt: string };
  withdrawn_reason?: string | null;
  notification_id: number; title: string; body: string; created_at: string; read_at: string | null;
  superseded_at: string | null; summary: string | null; suggestion: string | null;
  events: AwarenessEvent[]; current: AwarenessConclusion | null;
  attentions: Array<{ id: string; kind: "task_progress" | "watch"; goal: string | null; version: number;
    status: "active" | "stopped"; task_id: string | null; progress_summary: string | null;
    next_check_at: string | null; report_at: string | null }>;
  delivery_summary: FollowupMessage["delivery_summary"];
}
export interface FollowupMessageTaskRef { id: string; title: string; }
export interface FollowupMessage extends FollowupReference { id: number; kind: "followup"; created_at: string; body: string; task_refs: FollowupMessageTaskRef[]; read_at: string | null; superseded_at: string | null; delivery_summary: { attempted: number; accepted: number; failed: number; skipped: number }; }
export interface FollowupMessagesPage { items: FollowupMessage[]; next_after_id: number | null; next_before_id: number | null; }
export interface FollowupCheckpointInput { kind: FollowupNodeKind; at: string; purpose: string; explicit_time: boolean; }
export interface FollowupSetRequest { task_id: string; expected_task_version: number; expected_followup_version: number | null; agreement: string; first_checkpoint?: FollowupCheckpointInput | null; remove_checkpoint_ids?: string[]; min_contact_interval_minutes?: number | null; source_quote: string; request_id: string; }
export interface FollowupFeedbackRequest extends CalendarReviewRef { task_id: string; expected_task_version: number; expected_followup_version: number; report: "updated" | "not_done" | "completed" | "cancelled"; source_quote: string; summary?: string | null; blocker?: string | null; contact_after?: string | null; next_contact?: FollowupNextContact | null; scheduled_time?: TaskDeadline | null; deadline?: TaskDeadline | null; request_id: string; }
export interface FollowupStopRequest { task_id: string; expected_task_version: number; expected_followup_version: number; source_quote: string; request_id: string; }
export interface FollowupRetryRequest { task_id: string; expected_task_version: number; expected_followup_version: number; request_id: string; }
export interface FollowupPreferencesRequest { window_start: string; window_end: string; expected_version: number; request_id: string; }

export interface SessionSummary {
  id: string;
  title: string;
  archived?: boolean;
  agent_id: string;
  model: string;
  created_at: string;
  updated_at: string;
}

export interface SessionMessage {
  id: string;
  role: MessageRole;
  content: string;
  created_at: string;
  run_ids?: string[];
  reply_to_notification?: { notification_id: number; title: string; body: string } | null;
}

export interface SearchHit {
  session_id: string;
  title: string;
  updated_at: string;
  archived: boolean;
  message_id: string | null;
  role: MessageRole | null;
  snippet: string;
}

export interface SearchResults {
  items: SearchHit[];
  has_more: boolean;
}

export interface SessionDetail extends SessionSummary {
  messages: SessionMessage[];
}

export interface AssistantTaskRef {
  id: string;
  title: string;
  description: string;
  status: PersonalTaskStatus;
  version: number;
  deadline: TaskDeadline | null;
  planning: PersonalTaskPlanning;
}
export interface AssistantReminderRef {
  id: string;
  task_id: string;
  status: "active" | "paused" | "cancelled" | "fired" | "missed";
  version: number;
  next_fire_at: string | null;
}
export interface AssistantResultItem extends Omit<AssistantTaskRef, "deadline"> {
  deadline?: string | null;
  reminder_summary?: string | null;
}
export interface AssistantResultSet {
  id: string;
  assistant_id: string;
  run_id: string;
  call_id: string;
  items: AssistantResultItem[];
  created_at: string;
}
export interface AssistantOperationError { code: string; message: string; }
export interface BackgroundJobReference { id: string; version: number; lifecycle: "active" | "stopped" | "finished" | "expired" | "archived"; next_fire_at: string | null; href: string; }
export type BackgroundLifecycle = BackgroundJobReference["lifecycle"];
export type BackgroundExecutionState = "queued" | "preparing" | "dispatched" | "settled";
export type BackgroundOutcome = "completed" | "partial" | "failed" | "cancelled" | "expired" | "interrupted" | "superseded" | "needs_attention";
export interface BackgroundExecutionSummary { id: string; state: BackgroundExecutionState; outcome: BackgroundOutcome | null; created_at: string; }
export interface BackgroundJob extends Omit<BackgroundJobReference, "href"> {
  created_at: string; updated_at: string; title: string; objective: string; instructions: string; expected_output: string; constraints: string[];
  input_refs: Array<{ kind: "url" | "file" | "artifact"; value: string; label: string | null }>;
  source: { entry: "workbench" | "assistant" | "web"; session_id: string | null; run_id: string | null; call_id: string | null };
  task_id: string | null; schedule: BackgroundSchedule; valid_until: string | null; occurrence_ttl_seconds: number | null;
  continuity: "independent" | "continue"; context_epoch: number; notification_mode: "each" | "silent"; next_fire_at: string | null; blocked_execution_id: string | null;
}
export interface BackgroundJobListItem extends BackgroundJob { latest_execution: BackgroundExecutionSummary | null; }
export type BackgroundSchedule =
  | { kind: "immediate" }
  | { kind: "at"; at: string }
  | { kind: "daily"; local_time: string; timezone: string }
  | { kind: "weekly"; weekdays: number[]; local_time: string; timezone: string }
  | { kind: "monthly"; day: number; local_time: string; timezone: string }
  | { kind: "yearly"; month: number; day: number; local_time: string; timezone: string };
export interface BackgroundJobDetail { job: BackgroundJob; latest_execution: BackgroundExecutionSummary | null; task_title: string | null; }
export interface BackgroundJobPage { items: BackgroundJobListItem[]; next_before_id: string | null; }
export interface BackgroundControlReceipt {
  request_id: string; execution_id: string; status: "pending" | "claimed" | "applied" | "stale" | "failed"; reason: string | null;
}
export type BackgroundControl = {
  run_id: string; target_version: string; summary: string; expires_at: string | null;
} & ({ action: "approval"; approval_id: string; call_id: string; target_path: string | null; preview: string | null } | { action: "resume" });
export interface BackgroundExecution {
  controls?: BackgroundControl[]; control_reason?: string | null; last_control?: BackgroundControlReceipt | null;
  id: string; job_id: string; job_version: number; context_epoch: number; created_at: string; updated_at: string;
  trigger_kind: "immediate" | "scheduled" | "catchup" | "coalesced"; scheduled_first_at: string | null; scheduled_last_at: string | null;
  state: BackgroundExecutionState; run_id: string | null; previous_execution_id: string | null; effective_deadline: string | null; timeout_at: string | null;
  started_at: string | null; settled_at: string | null; outcome: BackgroundOutcome | null; stop_reason: "user" | "expired" | "timeout" | "host_shutdown" | null;
  result: { schema_version: 1; completion: "completed" | "partial" | "blocked"; answer: string; completed_items: string[]; remaining_items: string[]; conclusions: string[]; artifact_ids: string[]; made_progress: boolean } | null;
  raw_final_text: string | null; error_code: string | null; error_message: string | null; cancel_requested_at: string | null;
  artifacts: Array<{ id: string; execution_id: string; relative_path: string; display_name: string; mime_type: string; size_bytes: number; sha256: string; created_at: string }>;
  run_state?: unknown; control_status?: "cancelling" | "recoverable" | null; approval_id?: string; child_run_ids: string[];
}
export interface BackgroundExecutionPage { items: BackgroundExecution[]; next_before_id: string | null; }
export type BackgroundJobReceipt = BackgroundJobReference;
export interface BackgroundCancelReceipt { execution_id: string; run_id: string | null; status: "requested" | "already_terminal"; outcome?: BackgroundOutcome | null; }
export interface AssistantBatchItemResult {
  index: number;
  outcome: "succeeded" | "failed";
  task_refs: AssistantTaskRef[];
  reminder_refs: AssistantReminderRef[];
  error: AssistantOperationError | null;
}
export interface CalendarInterval { start: string; end: string; }
export interface CalendarSearch { from: string; until: string; duration_minutes?: number; }
export interface CalendarSelection extends CalendarInterval { verifyWallTime?: boolean; constraints?: CalendarSearch; }
export interface CalendarItem {
  task_id: string; version: number; title: string; kind: PersonalTaskKind; status: PersonalTaskStatus;
  start: TaskDeadline | null; end: TaskDeadline | null; deadline: TaskDeadline | null;
  busy: boolean; estimated: boolean; related_task_id: string | null; reason?: string | null;
}
export interface CalendarCoverage {
  source: string; from: string; until: string; as_of: string;
  status: "complete" | "partial" | "unavailable" | "denied";
}
interface CalendarSnapshot {
  timezone: string; as_of: string; coverage: CalendarCoverage[]; uncertain: CalendarItem[];
}
export interface CalendarRange extends CalendarSnapshot { kind: "calendar_range"; items: CalendarItem[]; deadlines: CalendarItem[]; }
export interface CalendarSlots extends CalendarSnapshot {
  kind: "calendar_slots"; busy: CalendarInterval[]; free: CalendarInterval[];
  candidates: Array<CalendarInterval & { reasons: string[] }>; reasons: string[];
}
export interface CalendarWindow extends CalendarInterval { weekday: number; mode: "allow" | "block" | "prefer" | "avoid"; }
export interface CalendarPreferences { kind?: "calendar_preferences"; version: number; timezone: string; windows: CalendarWindow[]; }
export interface CalendarChange {
  task_id?: string | null; title: string; before_version?: number | null; after_version?: number | null; before?: CalendarInterval | null; after?: CalendarInterval | null; reason?: string | null;
}
export type CalendarDecision = "accept_change" | "accept_overlap" | "accept_risk" | "abandon";
export interface CalendarCheck {
  timezone?: string;
  kind: "calendar_check"; changes: CalendarChange[]; conflicts: CalendarReview["conflicts"];
  risks: string[]; alternatives: CalendarInterval[]; violations: string[]; impacts: string[];
}
export interface CalendarReview {
  reselect?: "tasks.create" | "tasks.update" | "followups.feedback" | null;
  timezone?: string;
  request_id: string; version: number; display_digest: string; origin: "web" | "tool"; run_id?: string | null;
  summary: string; changes: CalendarChange[]; conflicts: Array<CalendarInterval & { task_id: string; title: string; target_id?: string }>;
  risks: string[]; impacts?: string[]; alternatives: CalendarInterval[]; decisions: CalendarDecision[];
}
export interface CalendarReceipt { operation?: AssistantOperationName; timezone?: string; impacts?: string[]; receipt_id: string; summary: string; changes: CalendarChange[]; can_undo: boolean; }
export type AssistantOperationName =
  | "calendar.query" | "calendar.freebusy" | "calendar.check" | "calendar.preferences.get" | "calendar.preferences.set"
  | "calendar.resolve" | "calendar.receipt" | "calendar.undo" | "calendar.presented"
  | "tasks.query" | "tasks.get" | "tasks.create" | "tasks.update" | "tasks.status"
  | "reminders.create" | "reminders.update" | "reminders.status" | "requests.list"
  | "requests.get" | "requests.save" | "requests.abandon" | "results.get"
  | "batch.prepare" | "batch.apply" | "plans.save" | "plans.apply"
  | "followups.get" | "followups.set" | "followups.feedback" | "followups.stop"
  | "followups.preferences.get" | "followups.preferences.update" | "followups.retry";
export interface AssistantOperationResult {
  schema_version: 1;
  operation: AssistantOperationName;
  outcome: "succeeded" | "failed" | "partial";
  data: unknown;
  calendar_review?: CalendarReview | null;
  calendar_suggestion?: CalendarReview | null;
  receipt_id?: string | null;
  calendar_receipt?: CalendarReceipt | null;
  impacts?: string[];
  task_refs: AssistantTaskRef[];
  reminder_refs: AssistantReminderRef[];
  changes: Array<{ id: string; action: "cancelled" | "rescheduled" | "paused"; reason: string | null; next_fire_at: string | null; version: number }>;
  error: AssistantOperationError | null;
  result_set_id: string | null;
  request_id: string | null;
  items: AssistantBatchItemResult[];
  background_job_refs?: BackgroundJobReference[];
}
export interface AssistantOperation {
  operation_key: string;
  assistant_id: string;
  origin?: "tool" | "web";
  run_id: string | null;
  call_id: string | null;
  tool_name: string;
  arguments_hash: string;
  request_id: string | null;
  result: AssistantOperationResult;
  created_at: string;
}
export interface AssistantRunResults {
  schema_version: 1;
  run_id: string;
  result_sets: AssistantResultSet[];
  operations: AssistantOperation[];
}
export interface AssistantProposalValues {
  title?: string | null;
  description?: string | null;
  status?: PersonalTaskStatus | AssistantReminderRef["status"] | null;
  version?: number | null;
  deadline?: string | null;
  planning?: PersonalTaskPlanning | null;
  reminder_summary?: string | null;
  reminder_rule?: ReminderRule | null;
}
export interface AssistantProposalItem {
  target: AssistantTaskRef | AssistantReminderRef;
  before: AssistantProposalValues;
  after: AssistantProposalValues;
  command: Record<string, unknown>;
}
export interface AssistantProposalPreview {
  request_id: string;
  version: number;
  hash: string;
  items: AssistantProposalItem[];
}

export type WorkKey = { kind: "job" | "attention"; target: string };
export interface WorkDetail extends WorkKey {
  title: string; state: "assistant" | "pausing" | "verify" | "user" | "completed";
  version: number; progress_version: number; generation: number; steps: string[]; done: string[]; retained: string[];
  reason: string | null; note: string | null; result: string | null; next_at: string | null;
  calls: { call_id: string; run_id: string; tool: string; status: string; context_epoch: number }[];
  executions: { id: string; outcome: string | null; state: string; context_epoch: number; error_message: string | null }[];
}
export interface DisplayMessage extends SessionMessage {
  related_work?: WorkKey[];
  background_execution_id?: string;
  reasoning?: string;
  pending?: boolean;
  execution?: MessageExecution;
  requestId?: string;
}

/** 本页消息的执行展示，不作为历史思考持久化。 */
export interface MessageExecution {
  stage: "sending" | "processing" | "thinking" | "responding" | "tool_running" | "stopping" | "completed" | "failed" | "cancelled" | "abandoned" | "waiting_approval" | "waiting_delegation" | "recoverable" | "unknown";
  error: ErrorEnvelope["error"] | null;
  statusError: string;
  submittedText: string;
}

export interface RunStep {
  id: string;
  sequence: number;
  kind: "model" | "tool";
  status: "running" | "completed" | "failed" | "cancelled" | "approval_required" | "interrupted" | "uncertain";
  started_at: string;
  completed_at: string;
  call_id: string | null;
}

export interface ErrorEnvelope {
  error: {
    code: string;
    message: string;
    retryable?: boolean;
    details?: unknown;
  };
}

export interface StreamEvent {
  event: string;
  data: Record<string, unknown>;
    id?: string;
}

export interface RunAcceptedData {
  session_id: string;
  run_id: string;
}

export interface AgentOption {
  id: string;
  name: string;
  description: string;
}

export interface WorkspaceOptions {
  agents: AgentOption[];
  models: string[];
  default_agent_id: string;
  default_model: string;
}

export interface ToolExecution {
  approval_preview?: string;
  result_ref?: string;
  result_truncated?: boolean;
  call_id: string;
  name: string;
  status: string;
  started_at: string;
  completed_at: string;
  arguments: Record<string, unknown>;
  result: string;
  error: string;
}

export interface RunActivity {
  run_id: string;
  status: string;
  approval_id: string | null;
  approval_call_id?: string | null;
  child_run_id: string | null;
  child_run_ids?: string[];
  tools: ToolExecution[];
  error?: ErrorEnvelope["error"] | null;
  steps?: RunStep[];
  event_sequence?: number;
    control_revision?: number;
    generation?: string;
    committing?: boolean;
    cancellation?: {
      request_id: string; requested_at: string; phase: "requested" | "draining" | "blocked" | "settled";
      pending_operation_count: number; pending_child_count: number; effect: "local_only" | "remote_unknown";
      diagnostic: string | null;
    } | null;
}

export interface CancelReceipt {
  run_id: string; disposition: "accepted" | "already_requested" | "already_ended" | "committing_success" | "not_found";
  request_id: string | null; control_revision: number; outcome: string | null; requested_at: string | null;
}

export interface ModelSetting {
  name: string;
  provider: string;
  model_id: string;
  context_window: number;
  capabilities: string[];
  status: string;
  reasoning_mode: string;
  api_key_configured: boolean;
  preferred: boolean;
}

export interface ToolSetting {
  name: string;
  description: string;
  source: string;
  enabled: boolean;
  needs_approval: boolean;
}

export interface SkillSetting {
  name: string;
  description: string;
  emoji: string;
  enabled: boolean;
  always_load: boolean;
}

export interface McpServerSetting {
  name: string;
  transport: string;
  endpoint: string;
  state: string;
  detail: string;
  tool_count: number;
}

export interface RuntimeSettings {
  general: {
    stream: boolean;
    max_context_tokens: number;
    keep_recent_messages: number;
    exec_timeout: number;
    scheduler_enabled: boolean;
  };
  models: ModelSetting[];
  tools: ToolSetting[];
  skills: SkillSetting[];
  mcp_enabled: boolean;
  mcp_servers: McpServerSetting[];
}

export type RunPhase =
  | "idle"
  | "running"
  | "stopping"
  | "completed"
  | "failed"
  | "cancelled"
  | "suspended"
  | "recoverable";


export interface AssistantEpisode { id: string; title: string; title_kind: "fallback" | "generated"; started_at: string; last_finished_at: string | null; closed_at: string | null; revision: number; turn_count: number; }
export type AssistantHistoryTarget = { kind: "episode" | "turn" | "topic"; id: string };
export interface AssistantWorkRef { kind: "personal_task" | "reminder" | "background_job" | "background_execution" | "artifact"; entity_id: string; task_id?: string | null; }
export interface AssistantTurn { related_work?: WorkKey[]; requires_recheck?: boolean; background_execution_id?: string; id: string; seq: number; episode_id: string; user_message_id: string; user_text: string; assistant_text: string | null; accepted_at: string; finished_at: string | null; run_id: string; phase: "preparing" | "active" | "ended"; outcome: "completed" | "failed" | "cancelled" | "abandoned" | null; error_code: string | null; error_message: string | null; reply_to_notification: SessionMessage["reply_to_notification"]; work_refs: AssistantWorkRef[]; fragment_state: "pending" | "ready" | "failed"; }
export type AssistantActiveTurn = Omit<AssistantTurn, "user_text" | "assistant_text" | "reply_to_notification" | "work_refs"> & {
  can_retry_mobile?: boolean;
  mobile_continue?: AssistantHistoryTarget & { label?: string; at?: string };
};
export interface AssistantOrganizing { failed_batch_ids: string[]; pending: number; failed: number; running_batch_id: string | null; index_failed_turn_ids: string[]; index_failed_count: number; blocked_batch_id: string | null; blocked_reason: string | null; }
export interface AssistantState { current_episode: AssistantEpisode | null; episode_idle_remaining_ms: number | null; active_turn: AssistantActiveTurn | null; focus: { topic_id: string; unique_episode_id?: string; focus_version: number; title: string; summary_state: "missing" | "ready" | "dirty"; read_target: AssistantHistoryTarget } | null; model_id: string; organizing: AssistantOrganizing; }
export interface AssistantAccepted { episode_id: string; turn_id: string; user_message_id: string; run_id: string; duplicate: boolean; phase: AssistantTurn["phase"]; }
export interface AssistantMessageRequest { client_request_id: string; content: string; reply_to_notification_id?: number; continue_ref?: AssistantHistoryTarget; }
export interface AssistantPage<T> { items: T[]; next_cursor: string | null; }
export interface AssistantTurnPage { items: AssistantTurn[]; next_cursor: number | null; }
export interface AssistantTopic { id: string; title: string; scope_text: string; revision: number; summary_version: number | null; summary_state: "missing" | "ready" | "dirty"; created_at: string; updated_at: string; }
export interface AssistantSummaryItem { text: string; source_ids: string[]; }
export interface AssistantTopicSummary { goal: AssistantSummaryItem | null; confirmed: AssistantSummaryItem[]; proposals: AssistantSummaryItem[]; open_questions: AssistantSummaryItem[]; related_work: AssistantWorkRef[]; }
export interface AssistantCoverage { linked_fragments: number; covered_fragments: number; pending_fragments: number; failed_fragments: number; global_unorganized_turns: number; scope: "topic" | "turn" | "episode"; }
export interface AssistantSourceRef { turn_id: string; raw_revision: number; role: "user" | "assistant"; start_char: number; end_char: number; fragment_id?: string | null; }
export interface AssistantReadRecord { ref: AssistantSourceRef; episode_id: string; turn_seq: number; accepted_at: string; outcome: AssistantTurn["outcome"]; text: string; }
export interface AssistantTopicDetail extends Omit<AssistantTopic, "created_at" | "updated_at"> { summary: AssistantTopicSummary | null; coverage: AssistantCoverage; work_refs: AssistantWorkRef[]; read_target: AssistantHistoryTarget; }
export interface AssistantHistoryRead { target: AssistantHistoryTarget; summary: AssistantTopicSummary | null; summary_version: number | null; summary_state: AssistantTopic["summary_state"] | null; corrections: { id: string; source_ref: AssistantSourceRef; note: string }[]; records: AssistantReadRecord[]; work_refs: AssistantWorkRef[]; coverage: AssistantCoverage; next_cursor: string | null; }
export interface AssistantSearchCandidate { kind: "topic" | "raw"; id: string; read_target: AssistantHistoryTarget; read_cursor: string | null; title: string | null; excerpt: string; source_refs: AssistantSourceRef[]; summary_version: number | null; summary_state: AssistantTopic["summary_state"] | null; updated_at: string; work_refs: AssistantWorkRef[]; organized: boolean; }
export interface AssistantHistorySearch { items: AssistantSearchCandidate[]; truncated: boolean; retrieval_status: { mode: "hybrid" | "keyword_only"; embedding: "ready" | "not_configured" | "failed" | "not_used"; error_code: string | null; error_message: string | null }; }
export interface AssistantBatchStatus { id: string; kind: string; state: string; attempt: number; run_id: string; failure_stage: string | null; error_code: string | null; error_message: string | null; }

export type WorkKind = "collection" | "task_review" | "event_review" | "delegation";
export type GroupKind = "source" | "attention" | "job";
export interface WorkTarget { kind: GroupKind | "check" | "collection" | "event" | "report"; id: string }
export interface WorkFilter {
  type?: WorkKind; status?: string; source_id?: string; attention_id?: string; task_id?: string;
  unlinked?: boolean; execution_id?: string;
}
export interface WorkPage<T> { items: T[]; next_cursor: string | null }
export interface WorkLink {
  scope: "job" | "execution"; job_id: string; execution_id: string | null;
  attention_id: string | null; check_id: string | null;
}
export interface WorkRefs {
  source_ids: string[]; attention_ids: string[]; task_ids: string[]; links: WorkLink[]; unlinked: boolean;
}
export interface WorkGroup extends WorkRefs {
  group_kind: GroupKind; id: string; title: string; status: string; last_at: string; next_at: string | null;
  collection_count: number; review_count: number; run_count: number; unchanged_count: number;
  last_unchanged_at: string | null; error_code: string | null;
}
export interface WorkRecord extends WorkRefs {
  kind: WorkKind; id: string; at: string; status: string; summary: string | null; error_code: string | null;
  run_id: string | null; event_id: string | null; notification_id: number | null;
  job_id: string | null; execution_id: string | null;
}
export interface WorkSource extends WorkGroup {
  version: number; actions: string[]; interval: number; gap: boolean; last_success: string | null; coverage_from: string | null;
}
export interface WorkAttention extends WorkGroup {
  version: number; actions: string[]; kind: "task_progress" | "watch"; goal: string; task_id: string | null;
  progress_summary: string | null; report_at: string | null; next_check_at: string | null; end_condition: string | null;
  expected_result: string | null; waiting_for: string | null; expected_at: string | null; latest_basis: string | null;
}
export interface WorkCollection extends WorkRecord {
  due: string; current_coverage: { coverage_from: string | null; last_success: string | null; gap: number; status: string };
  page_count: number; item_count: number; new_count: number; started: string; finished: string | null;
  trigger: string; source_version: number; events: Array<{ id: string; fields: AwarenessEvent["fields"]; status: string }>;
}
export interface WorkCheck extends WorkRecord {
  coverage: "covered" | "unavailable" | "unresolved" | null;
  attempt: number; actions: string[]; attempts: Array<{ attempt: number; run_id: string; outcome: string | null }>;
  trigger_kind: string; prior_check_id: string | null; relation_kind: string | null; retry_at: string | null;
}
export interface WorkReceipt { id: string; action: string; status: string; affected_ids: string[]; new_check_id: string | null }
export interface WorkDetailMap {
  sources: WorkSource; attentions: WorkAttention; collections: WorkCollection; checks: WorkCheck;
}
