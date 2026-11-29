import type { FollowupMessage } from "./types";

export function AssistantFollowupMessage({
  message,
  onReply,
  onOpenTask,
}: {
  message: FollowupMessage;
  onReply: (notificationId: number, title: string) => void;
  onOpenTask: (taskId: string) => void;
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
  const title = message.task_refs[0]?.title || "事务跟进";

  return <article id={`followup-message-${message.id}`} className="message followup-message" aria-label="事务跟进消息">
    <span className="sr-only">dotClaw 跟进</span>
    <div className="followup-message__heading">
      <strong>事务跟进</strong>
      <time dateTime={message.created_at}>{new Date(message.created_at).toLocaleString("zh-CN", { dateStyle: "medium", timeStyle: "short" })}</time>
    </div>
    {message.superseded_at && <p className="followup-message__stale">这条跟进已被后续反馈或安排替代，内容保留供查看。</p>}
    <div className="message-content">{message.body}</div>
    {message.task_refs.length ? <div className="followup-message__tasks">
      {message.task_refs.map((task) => <button key={task.id} type="button" onClick={() => onOpenTask(task.id)}>查看事务：{task.title}</button>)}
    </div> : <p className="followup-message__unavailable">关联事务已删除或不可用。</p>}
    <details className="followup-message__delivery-details">
      <summary>投递详情</summary>
      <p>尝试 {delivery.attempted} · 已接受 {delivery.accepted} · 失败 {delivery.failed} · 跳过 {delivery.skipped}</p>
      {deliveryText && <p className="followup-message__delivery">{deliveryText}</p>}
    </details>
    <div className="message-actions"><button type="button" disabled={!message.task_refs.length} onClick={() => onReply(message.id, title)}>回复这条跟进</button></div>
  </article>;
}
