import type { FollowupMessage, WorkTarget } from "./types";
import type { ApiError } from "./api";
import { FollowupEvidence } from "./FollowupEvidence";

export function followupTitle(message: FollowupMessage) {
  if (message.purpose === "correction") return "汇报更正";
  if (message.purpose === "report") return "助理汇报";
  if (message.strategy === "awareness") return "助理询问";
  return message.task_refs[0]?.title || "历史跟进";
}

export function AssistantFollowupMessage({
  message, inline = false,
  onReply,
  onOpenTask,
  onOpenMessage, onNavigateWork, onDenied, revision,
}: {
  message: FollowupMessage;
  inline?: boolean;
  onReply: (notificationId: number, title: string) => void;
  onOpenTask: (taskId: string) => void;
  onNavigateWork?: (ref: WorkTarget) => void;
  onOpenMessage?: (notificationId: number) => void;
  onDenied?: (id: number, error: ApiError) => void;
  revision?: number;
}) {
  const delivery = message.delivery_summary;
  const deliveryText = delivery.failed > 0
    ? "通知投递失败，站内消息仍可查看。"
    : delivery.attempted > 0
      ? "通知投递结果未知，不会自动重发。"
      : delivery.accepted > 0
        ? "通知服务已接受投递。"
        : delivery.skipped > 0
          ? "通知已跳过，站内消息仍可查看。"
          : "";
  const title = followupTitle(message);
  const subject = inline && message.task_refs.length === 1 ? message.task_refs[0] : undefined;
  const allowed = message.can_reply ?? message.task_refs.length > 0;
  const heading = message.strategy === "awareness" || message.purpose === "report" ? title : "事务跟进";

  return <article id={inline ? undefined : `followup-message-${message.id}`} className={`message followup-message${inline ? " desk-report" : ""}`} aria-label={`${heading}消息`}>
    <span className="sr-only">dotClaw 跟进</span>
    <div className="followup-message__heading">
      <strong>{heading}</strong>
      {subject && <button type="button" title={subject.title} aria-label={`查看事务：${subject.title}`}
        onClick={() => onOpenTask(subject.id)}>{subject.title}</button>}
      <time dateTime={message.created_at}>{new Date(message.created_at).toLocaleString("zh-CN", { dateStyle: "medium", timeStyle: "short" })}</time>
    </div>
    <div className="message-content">{message.body}</div>
    <FollowupEvidence onNavigateWork={onNavigateWork} message={message} onOpen={onOpenMessage} onDenied={onDenied} revision={revision} />
    {!subject && message.task_refs.length ? <div className="followup-message__tasks">
      {message.task_refs.map((task) => <button key={task.id} type="button" onClick={() => onOpenTask(task.id)}>查看事务：{task.title}</button>)}
    </div> : null}
    {!inline && <details className="followup-message__delivery-details">
      <summary>投递详情</summary>
      <p>尝试 {delivery.attempted} · 已接受 {delivery.accepted} · 失败 {delivery.failed} · 跳过 {delivery.skipped}</p>
      {deliveryText && <p className="followup-message__delivery">{deliveryText}</p>}
    </details>}
    {(allowed || inline) && <div className="message-actions">
      {allowed && <button type="button" onClick={() => onReply(message.id, subject?.title || title)}>
        {message.basis_status === "unavailable" ? "询问原文" : inline ? "追问" : "回复这条跟进"}
      </button>}
      {inline && <button type="button" onClick={() => onOpenMessage?.(message.id)}>查看进展</button>}
    </div>}
  </article>;
}
