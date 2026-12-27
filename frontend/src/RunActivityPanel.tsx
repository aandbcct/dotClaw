import { useEffect, useRef, useState, type ReactNode } from "react";
import type { DisplayMessage, RunActivity, ToolExecution } from "./types";
import { RunDiagnosticLink } from "./OperationsLink";
import { CopyButton } from "./MessageContent";
import { approvalDetailsReady, ToolApprovalSummary, ToolResultView } from "./ToolPresentation";
import { AssistantBatchPreview } from "./AssistantBatchPreview";
import type { AssistantPreviewState } from "./useAssistantResults";
import { watchRunActivity } from "./api";

interface RunActivityPanelProps {
  message: DisplayMessage; activities: RunActivity[]; canControl: boolean;
  onLoadRun: (runId: string) => void; onCheckStatus: (runId?: string) => void;
  onRestoreInput: () => void; onApprove: (runId: string, approved: boolean) => void;
  onResumeDelegation: (runId: string) => void; onResumeRun: (runId: string) => void;
  onAbandon: (runId: string) => void; abandoningRunId: string | null;
  assistantPreviewFor?: (runId: string, callId: string) => AssistantPreviewState | null;
  onRetryAssistantPreview?: (runId: string) => void;
  children?: ReactNode;
  desktopActions?: ReactNode;
}
const LABELS: Record<string, string> = {
  sending: "正在发送", processing: "处理中", thinking: "正在思考", responding: "正在生成", tool_running: "正在执行工具", stopping: "正在停止",
  completed: "已完成", failed: "运行异常", cancelled: "已停止", unknown: "结果待确认", running: "执行中", approval_required: "等待审批",
  waiting_approval: "等待审批", waiting_delegation: "等待子任务", recoverable: "可恢复", interrupted: "已中断", uncertain: "结果待确认", abandoned: "已放弃",
};
const activeStages = new Set(["sending", "processing", "thinking", "responding", "tool_running", "stopping", "waiting_approval", "waiting_delegation", "recoverable", "unknown"]);

/** 思考与步骤分别展示真实来源；正文和操作仍属于同一条助手消息。 */
export function RunActivityPanel({ message, activities, canControl, onLoadRun, onCheckStatus, onRestoreInput, onApprove, onResumeDelegation, onResumeRun, onAbandon, abandoningRunId, assistantPreviewFor, onRetryAssistantPreview, desktopActions, children }: RunActivityPanelProps) {
  const execution = message.execution;
  const active = Boolean(execution && activeStages.has(execution.stage));
  const [expanded, setExpanded] = useState(active);
  const [confirmingRunId, setConfirmingRunId] = useState<string | null>(null);
  const wasActive = useRef(active);
  useEffect(() => {
    if (active !== wasActive.current) { setExpanded(active); wasActive.current = active; }
  }, [active]);
  useEffect(() => {
    if (confirmingRunId && (!canControl || activities.find((activity) => activity.run_id === confirmingRunId)?.status !== "recoverable")) setConfirmingRunId(null);
  }, [activities, canControl, confirmingRunId]);
  function toggle(): void {
    const open = !expanded; setExpanded(open);
    if (open) for (const id of message.run_ids || []) onLoadRun(id);
  }
  const abandoned = execution?.stage === "abandoned" || (!execution && activities.find((activity) => activity.run_id === message.run_ids?.[0])?.status === "abandoned");
  const failed = activities.find((activity) => activity.status !== "abandoned" && activity.error);
  const error = abandoned ? null : execution?.error || failed?.error;
  // 多个运行共用消息时只定位提供本条错误的运行，无法定位时保留展开后的逐项入口。
  const diagnosticId = message.run_ids?.length === 1 ? message.run_ids[0]
    : error && error === failed?.error ? failed.run_id : undefined;
  // 已完成的回答先呈现正文。运行、异常和待确认信息仍留在正文前面。
  const settled = desktopActions && !abandoned && !error && !execution?.statusError
    && (!execution || execution.stage === "completed") && !canControl;
  const process = expanded && <div className="execution-process">
      {message.reasoning && <details className="reasoning"><summary>思考过程</summary><p>{message.reasoning}</p></details>}
      {(message.run_ids || []).map((runId) => {
        const activity = activities.find((item) => item.run_id === runId);
        const controllable = canControl && !abandoningRunId && runId === message.run_ids?.[0] && activity && !activity.committing && (!activity.cancellation || activity.cancellation.phase === "settled") && ["waiting_approval", "waiting_delegation", "recoverable"].includes(activity.status);
        const approvalTool = activity?.approval_call_id ? activity.tools.find((tool) => tool.call_id === activity.approval_call_id) : undefined;
        const batchApply = approvalTool?.name === "builtin.assistant.batch.apply";
        const previewArgumentsValid = typeof approvalTool?.arguments?.request_id === "string"
          && Number.isInteger(approvalTool.arguments.expected_version)
          && typeof approvalTool.arguments.proposal_hash === "string";
        const assistantPreview = batchApply
          ? previewArgumentsValid
            ? assistantPreviewFor?.(runId, approvalTool.call_id) || null
            : { status: "error" as const, preview: null, error: "批准参数不完整，无法核对保存的提案。" }
          : null;
        const previewReady = batchApply ? assistantPreview?.status === "loaded" : approvalTool && approvalDetailsReady(approvalTool);
        return <section className="run-activity" aria-label={`运行过程 ${runId}`} key={runId}>
          {!activity ? <p className="muted">执行记录尚未读取。<button type="button" onClick={() => onLoadRun(runId)}>读取执行记录</button></p> : <>
            {activity.committing && !activity.cancellation && <p role="status">正在保存结果，请稍候。</p>}
            {activity.cancellation?.phase === "blocked" && <p role="status">停止尚未完成：{activity.cancellation.pending_child_count ? "仍在等待子任务停止" : activity.cancellation.pending_operation_count ? "仍在等待执行中的操作结束" : "尚未确认外部操作是否已停止"}。</p>}
            {activity.cancellation?.effect === "remote_unknown" && activity.cancellation.phase === "settled" && ["cancelled", "abandoned"].includes(activity.status) && <p className="muted">本地已停止，远端执行结果未确认。</p>}
            <ol className="execution-steps">
              {activity.steps ? activity.steps.map((step) => <li key={step.id} className={`execution-step execution-step--${step.status}`}>
                {step.kind === "model" ? <div className="execution-event"><div className="tool-step-heading"><strong>模型调用</strong><span>{LABELS[step.status]}</span></div><StepTime start={step.started_at} end={step.completed_at} /></div> : <ToolStep tool={activity.tools.find((tool) => tool.call_id === step.call_id)} status={step.status} />}
              </li>) : activity.tools.map((tool) => <li className={`execution-step execution-step--${tool.status}`} key={tool.call_id}><ToolStep tool={tool} /></li>)}
            </ol>
            {(activity.child_run_ids ?? (activity.child_run_id ? [activity.child_run_id] : [])).map((id) => <ChildRunObservation key={id} runId={id} />)}
            {activity.status === "waiting_approval" && <div className="approval-card" role="group" aria-label="工具审批"><div><strong>需要你的批准</strong>{batchApply ? <AssistantBatchPreview state={assistantPreview} onRetry={() => previewArgumentsValid ? onRetryAssistantPreview?.(runId) : onCheckStatus(runId)} /> : <ToolApprovalSummary tool={approvalTool} />}</div><button type="button" disabled={!controllable} onClick={() => onApprove(runId, false)}>拒绝</button><button type="button" disabled={!controllable || !approvalTool || !previewReady} onClick={() => onApprove(runId, true)}>批准并继续</button>{!batchApply && !previewReady && <button type="button" onClick={() => onCheckStatus(runId)}>重新查询审批</button>}</div>}
            {activity.status === "waiting_delegation" && <div className="approval-card"><span>父任务正在等待子任务</span><button type="button" disabled={!controllable} onClick={() => onResumeDelegation(runId)}>继续父任务</button></div>}
            {activity.status === "recoverable" && <div className="approval-card"><span>可从已保存的检查点恢复；不会重放已丢失的逐字增量。</span><button type="button" disabled={!controllable || confirmingRunId === runId} onClick={() => onResumeRun(runId)}>恢复运行</button>
              {confirmingRunId === runId ? <div className="abandon-confirm" role="group" aria-label="确认放弃运行"><p>放弃后不能恢复；已执行的操作不会撤销。</p><button type="button" onClick={() => setConfirmingRunId(null)}>取消放弃</button><button type="button" disabled={!controllable} onClick={() => { setConfirmingRunId(null); onAbandon(runId); }}>确认放弃</button></div> : <button type="button" disabled={!controllable} onClick={() => setConfirmingRunId(runId)}>{abandoningRunId === runId ? "放弃中…" : "放弃本次运行"}</button>}
            </div>}
            {activity.status === "abandoned" && <p className="muted">运行已放弃，检查点已清理；已执行的操作不会撤销。</p>}
          </>}
          <footer className="run-id"><span>运行 ID：{runId}</span><CopyButton label="复制运行 ID" getText={() => runId} /><RunDiagnosticLink runId={runId} /></footer>
        </section>;
      })}
    </div>;
  return <div className="message-execution">
    {!settled && <>
      <div className="execution-status" role="status">
      {active && !["unknown", "recoverable", "waiting_approval", "waiting_delegation"].includes(execution!.stage) ? <span className="execution-spinner" aria-hidden="true" /> : <span aria-hidden="true">{abandoned ? "⊘" : error ? "!" : active ? "◌" : "✓"}</span>}
      <span>{abandoned ? "已放弃" : execution ? LABELS[execution.stage] : "执行过程"}</span>
      <button type="button" aria-expanded={expanded} onClick={toggle}>{expanded ? "收起过程" : "执行记录"}</button>
    </div>
      {process}
    </>}
    {children}
    {desktopActions && <div className="message-actions">
      {desktopActions}
      {settled && (message.run_ids?.length || message.reasoning) ? <button type="button" aria-expanded={expanded} onClick={toggle}>
        {expanded ? "收起详情" : "执行详情"}
      </button> : null}
    </div>}
    {settled && process}
    {(error || execution?.statusError || execution?.stage === "unknown") && <div className={`execution-feedback ${execution?.stage === "unknown" ? "execution-feedback--unknown" : ""}`} role="alert">
      {error && <p>{error.message}</p>}
      {execution?.stage === "unknown" && !error && <p>结果待确认，请查询运行状态，不要重复发送。</p>}
      {execution?.statusError && <p>{execution.statusError}</p>}
      <div className="error-actions"><button type="button" onClick={() => { setExpanded(true); for (const id of message.run_ids || []) onLoadRun(id); }}>查看执行记录</button>{execution?.submittedText && <button type="button" onClick={onRestoreInput}>恢复原问题到输入框</button>}<button type="button" onClick={() => onCheckStatus(message.run_ids?.[0])}>查询运行状态</button>
        {!expanded && diagnosticId && <RunDiagnosticLink runId={diagnosticId} />}
      </div>
    </div>}
  </div>;
}
function ChildRunObservation({ runId }: { runId: string }) {
  const [open, setOpen] = useState(false);
  const [activity, setActivity] = useState<RunActivity | null>(null);
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    setError("");
    void watchRunActivity(null, runId, setActivity, controller.signal).catch((failure: unknown) => {
      if (!controller.signal.aborted) setError(failure instanceof Error ? failure.message : "读取子运行失败");
    });
    return () => controller.abort();
  }, [open, runId, retry]);
  return <details onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary>查看子任务执行过程</summary>
    {open && <>
      <p className="run-id">运行 ID：{runId}</p>
      {error && <p role="alert">{error}<button type="button" onClick={() => setRetry((value) => value + 1)}>重新查询</button></p>}
      {!activity && !error && <p>正在读取执行记录…</p>}
      {activity && <>
        <p>{LABELS[activity.status] || activity.status}</p>
        <ol className="execution-steps">{activity.tools.map((tool) => <li key={tool.call_id}><ToolStep tool={tool} /></li>)}</ol>
        {(activity.child_run_ids ?? (activity.child_run_id ? [activity.child_run_id] : [])).map((id) => <ChildRunObservation key={id} runId={id} />)}
      </>}
    </>}
  </details>;
}

function StepTime({ start, end }: { start: string; end: string }) {
  return start || end ? <span className="tool-time" title={[start, end].filter(Boolean).join(" → ")}>{start ? formatTime(start) : "未记录开始时间"}{end ? ` → ${formatTime(end)}` : ""}</span> : null;
}
function formatTime(value: string): string {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}
function ToolStep({ tool, status }: { tool?: ToolExecution; status?: string }) {
  const value = status || tool?.status || "";
  return <><div className="execution-event"><div className="tool-step-heading" title={tool?.name}><strong>{tool?.name || "工具调用"}</strong><span>{value === "completed" ? "调用结束" : LABELS[value] || value}</span></div>{tool && <StepTime start={tool.started_at} end={tool.completed_at} />}{tool && <div className="execution-event-data"><details><summary>参数</summary><pre>{JSON.stringify(tool.arguments, null, 2)}</pre></details>{(tool.result || tool.result_ref || tool.result_truncated) && <details><summary>{tool.status === "completed" ? "结果" : tool.status === "uncertain" ? "结果待确认" : "工具错误"}</summary><ToolResultView tool={tool} /></details>}</div>}</div>{tool?.error && <p className="inline-error">{tool.error}</p>}</>;
}
