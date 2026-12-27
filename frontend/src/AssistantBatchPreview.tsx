import { plannedStart, showInterval, showTime } from "./calendarTime";
import type { PersonalTaskPlanning, AssistantProposalItem } from "./types";
import type { AssistantPreviewState } from "./useAssistantResults";

const labels: Record<string, string> = {
  title: "标题", description: "描述", status: "状态", version: "版本", deadline: "截止时间",
  planning: "日程", reminder_summary: "提醒", reminder_rule: "提醒规则",
};
function displayValue(value: unknown, key: string): string {
  if (value === null || value === undefined || value === "") return "—";
  if (key === "planning") {
    const plan = value as PersonalTaskPlanning;
    const start = plannedStart(plan);
    const time = !start ? "待安排" : plan.end_time ? showInterval({ start: start.value, end: plan.end_time.value })
      : showTime(start.value) + (start.kind === "date" ? " 时间待定" : " 结束未知");
    return [plan.kind === "event" ? "事件" : "任务", time, plan.estimated && "估时", plan.busy === false && "不占用", plan.time_text, plan.related_task_id && "关联事件 " + plan.related_task_id].filter(Boolean).join(" · ");
  }
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}
function targetLabel(item: AssistantProposalItem): string {
  const target = item.target;
  return "task_id" in target ? `提醒 · ${target.id}` : `${target.title} · ${target.id}`;
}

/** 只展示服务端保存的前后快照；没有匹配快照时批准保持禁用。 */
export function AssistantBatchPreview({ state, onRetry }: { state: AssistantPreviewState | null; onRetry: () => void }) {
  if (!state || state.status === "loading") return <div className="assistant-batch-preview" role="status">正在读取已保存的批量差异…</div>;
  if (state.status !== "loaded" || !state.preview) return <div className="assistant-batch-preview" role="alert">
    <p>{state.error || "批准预览不可用"}</p><button type="button" onClick={onRetry}>重试加载预览</button>
  </div>;
  return <div className="assistant-batch-preview">
    <p>已核对提案 v{state.preview.version}，请确认以下变更：</p>
    <ol>{state.preview.items.map((item, index) => {
      const keys = [...new Set([...Object.keys(item.before), ...Object.keys(item.after)])];
      return <li key={`${item.target.id}:${index}`}>
        <strong>{targetLabel(item)}</strong>
        <dl>{keys.map((key) => <div key={key}>
          <dt>{labels[key] || key}</dt>
          <dd><del>{displayValue(item.before[key as keyof typeof item.before], key)}</del><span aria-hidden="true"> → </span><ins>{displayValue(item.after[key as keyof typeof item.after], key)}</ins></dd>
        </div>)}</dl>
      </li>;
    })}</ol>
  </div>;
}
