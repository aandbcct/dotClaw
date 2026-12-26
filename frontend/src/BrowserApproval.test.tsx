import { render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { RunActivityPanel } from "./RunActivityPanel";
import { ToolApprovalSummary } from "./ToolPresentation";
import type { ToolExecution } from "./types";

const page = { site: "fixture", action: "favorite", revision: "r7" };
const first = { target_id: "a1", summary: "第一项" };
const batch: ToolExecution = {
  call_id: "c", name: "builtin.browser.authorize", status: "waiting_approval",
  started_at: "", completed_at: "", result: "", error: "",
  arguments: { ...page, targets: [first, { target_id: "b2", summary: "第二项" }], limit: 1 },
};
const single = { ...batch, name: "builtin.browser.confirm", arguments: { ...page, action: "delete", ...first } };

function renderApproval(tool: ToolExecution) {
  const onApprove = vi.fn();
  render(<RunActivityPanel canControl abandoningRunId={null}
    message={{ id: "m", role: "assistant", content: "", created_at: "", run_ids: ["r"],
      execution: { stage: "waiting_approval", error: null, statusError: "", submittedText: "" } }}
    activities={[{ run_id: "r", status: "waiting_approval", approval_id: "a", approval_call_id: tool.call_id, child_run_id: null, tools: [tool] }]}
    onApprove={onApprove} onLoadRun={vi.fn()} onCheckStatus={vi.fn()} onRestoreInput={vi.fn()}
    onResumeDelegation={vi.fn()} onResumeRun={vi.fn()} onAbandon={vi.fn()} />);
  return onApprove;
}

it("批量审批逐项列出对象并区分对象数与申请额度", () => {
  render(<ToolApprovalSummary tool={batch} />);
  expect(screen.getByText("浏览器批量授权（尚未批准）")).toBeTruthy();
  expect(screen.getByText(/仅限本次任务的当前浏览器会话/)).toBeTruthy();
  expect(screen.getByText("站点：fixture · 动作：favorite · 页面版本：r7")).toBeTruthy();
  expect(screen.getByText("对象数量：2")).toBeTruthy();
  expect(screen.getByText("申请额度：最多 1 次")).toBeTruthy();
  expect(screen.getByText("对象编号：a1 · 摘要：第一项")).toBeTruthy();
  expect(screen.getByText("对象编号：b2 · 摘要：第二项")).toBeTruthy();
  expect(screen.getByText("原始参数").closest("details")?.querySelector("pre")?.textContent).toBe(JSON.stringify(batch.arguments, null, 2));
});

it("高影响审批只展示单次申请，摘要作为文本显示", () => {
  render(<ToolApprovalSummary tool={{ ...single, arguments: { ...single.arguments, summary: "<img>" } }} />);
  expect(screen.getByText("浏览器单次高影响操作（尚未批准）")).toBeTruthy();
  expect(screen.getByText(/仅限本次操作，每次均需审批/)).toBeTruthy();
  expect(screen.getByText("站点：fixture · 动作：delete · 页面版本：r7")).toBeTruthy();
  expect(screen.getByText("对象编号：a1 · 摘要：<img>")).toBeTruthy();
  expect(document.querySelector("img")).toBeNull();
  expect(screen.queryByText(/申请额度|已批准|执行成功/)).toBeNull();
});

it.each([
  { ...batch, arguments: { ...page, targets: [first] } },
  ...[0, 1.5, 3, "1"].map((limit) => ({ ...batch, arguments: { ...batch.arguments, limit } })),
  { ...batch, arguments: { ...page, targets: [], limit: 1 } },
  { ...batch, arguments: { ...page, targets: [first, first], limit: 1 } },
  { ...batch, arguments: { ...page, targets: Array.from({ length: 101 }, (_, i) => ({ ...first, target_id: String(i) })), limit: 1 } },
  { ...batch, arguments: { ...page, targets: [first, { target_id: "b2" }], limit: 1 } },
  { ...batch, arguments: { ...page, ...first, limit: 1 } },
  { ...single, arguments: { ...single.arguments, revision: " " } },
  { ...single, arguments: batch.arguments },
])("审批范围无法核对时禁止批准，仍可拒绝 %#", (tool) => {
  const onApprove = renderApproval(tool);
  expect(screen.getByText(/无法核对操作范围/)).toBeTruthy();
  expect(screen.queryByText(/对象编号：|申请额度：/)).toBeNull();
  expect(screen.getByText("原始参数").closest("details")?.querySelector("pre")?.textContent).toBe(JSON.stringify(tool.arguments, null, 2));
  const approve = screen.getByRole("button", { name: "批准并继续" }) as HTMLButtonElement;
  expect(approve.disabled).toBe(true);
  approve.click();
  screen.getByRole("button", { name: "拒绝" }).click();
  expect(onApprove).toHaveBeenCalledTimes(1);
  expect(onApprove).toHaveBeenCalledWith("r", false);
});

it.each([batch, single, { ...batch, name: "builtin.browser.confirm_extra", arguments: {} }])("合法审批和其他工具仍可批准 %#", (tool) => {
  const onApprove = renderApproval(tool);
  screen.getByRole("button", { name: "批准并继续" }).click();
  expect(onApprove).toHaveBeenCalledWith("r", true);
});

it.each(["other.authorize", "builtin.browser.confirm_extra", "builtin.browser.submit"])("%s 保留通用审批展示", (name) => {
  render(<ToolApprovalSummary tool={{ ...batch, name }} />);
  expect(screen.getByText(name)).toBeTruthy();
  expect(document.querySelector("pre")?.textContent).toBe(JSON.stringify(batch.arguments, null, 2));
  expect(screen.queryByText(/尚未批准/)).toBeNull();
});
