import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { RunActivityPanel } from "./RunActivityPanel";
import { OpenRunDiagnostic } from "./OperationsLink";
import type { DisplayMessage, RunActivity } from "./types";

const message: DisplayMessage = { id: "m", role: "assistant", content: "", created_at: "", run_ids: ["r"], execution: { stage: "processing", error: null, statusError: "", submittedText: "原问题" } };
const activity: RunActivity = { run_id: "r", status: "running", approval_id: null, child_run_id: null, tools: [{ call_id: "c", name: "读取文件", status: "failed", started_at: "", completed_at: "", arguments: { path: "demo" }, result: "", error: "没有权限" }], steps: [{ id: "r:1", sequence: 1, kind: "model", status: "completed", started_at: "", completed_at: "", call_id: null }, { id: "r:3", sequence: 3, kind: "tool", status: "failed", started_at: "", completed_at: "", call_id: "c" }] };
const actions = () => ({ onLoadRun: vi.fn(), onCheckStatus: vi.fn(), onRestoreInput: vi.fn(), onApprove: vi.fn(), onResumeDelegation: vi.fn(), onAbandon: vi.fn(), abandoningRunId: null, onResumeRun: vi.fn() });

it("成功提交保留期间明确显示保存结果，不能恢复或放弃", () => {
  render(<RunActivityPanel {...actions()} message={message} activities={[{ ...activity, status: "recoverable", committing: true }]} canControl />);
  expect(screen.getByText("正在保存结果，请稍候。")).toBeTruthy();
  expect((screen.getByRole("button", { name: "恢复运行" }) as HTMLButtonElement).disabled).toBe(true);
  expect((screen.getByRole("button", { name: "放弃本次运行" }) as HTMLButtonElement).disabled).toBe(true);
});

it("取消清理阻塞只显示待完成提示并禁审批，远端未知仅在本地终态说明", () => {
  const cancellation = { request_id: "request-private", requested_at: "time", phase: "blocked" as const, pending_operation_count: 1,
    pending_child_count: 0, effect: "remote_unknown" as const, diagnostic: "停止尚未完成" };
  const current = { ...activity, status: "waiting_approval", approval_id: "approval", approval_call_id: "c", cancellation };
  const { rerender } = render(<RunActivityPanel {...actions()} message={message} activities={[current]} canControl />);
  expect(screen.getByText(/停止尚未完成/)).toBeTruthy();
  expect((screen.getByRole("button", { name: "批准并继续" }) as HTMLButtonElement).disabled).toBe(true);
  expect(screen.queryByText(/request-private/)).toBeNull();
  rerender(<RunActivityPanel {...actions()} message={message} activities={[{ ...current, cancellation: { ...cancellation, pending_operation_count: 0 } }]} canControl />);
  expect(screen.getByText(/尚未确认外部操作是否已停止/)).toBeTruthy();
  rerender(<RunActivityPanel {...actions()} message={message} activities={[{ ...current, status: "cancelled", cancellation: { ...cancellation, phase: "settled" } }]} canControl />);
  expect(screen.getByText("本地已停止，远端执行结果未确认。")).toBeTruthy();
});

it("恢复阻断展示结果待确认并提示核对，不提供恢复按钮", () => {
  const uncertain = {
    ...activity,
    status: "failed",
    tools: [{ ...activity.tools[0], status: "uncertain", error: "工具结果待确认：外部操作可能已生效，请先核对。" }],
    steps: [{ ...activity.steps![1], status: "uncertain" as const }],
  };
  render(<RunActivityPanel {...actions()} message={message} activities={[uncertain]} canControl />);
  expect(screen.getByText("结果待确认")).toBeTruthy();
  expect(screen.getByText(/外部操作可能已生效，请先核对/)).toBeTruthy();
  expect(screen.queryByRole("button", { name: "恢复运行" })).toBeNull();
});

it("无正文立即显示真实处理反馈，思考默认折叠且完成折叠不反复关闭", async () => {
  const user = userEvent.setup(), callbacks = actions();
  const { rerender } = render(<RunActivityPanel {...callbacks} message={message} activities={[activity]} canControl={false} />);
  expect(screen.getByText("处理中").closest("[role=status]")).toBeTruthy();
  expect(screen.queryByText("思考过程")).toBeNull();
  expect(screen.getAllByRole("listitem")).toHaveLength(2);
  expect(screen.getByText("没有权限")).toBeTruthy();
  const thinking = { ...message, reasoning: "真实返回内容", execution: { ...message.execution!, stage: "thinking" as const } };
  rerender(<RunActivityPanel {...callbacks} message={thinking} activities={[activity]} canControl={false} />);
  const details = screen.getByText("思考过程").closest("details")!;
  expect(details.open).toBe(false);
  await user.click(screen.getByText("思考过程"));
  expect(screen.getByText("真实返回内容")).toBeTruthy();
  rerender(<RunActivityPanel {...callbacks} message={{ ...thinking, reasoning: "真实返回内容继续" }} activities={[activity]} canControl={false} />);
  expect(screen.getByText("思考过程").closest("details")?.open).toBe(true);
  const completed = { ...thinking, execution: { ...thinking.execution, stage: "completed" as const } };
  rerender(<RunActivityPanel {...callbacks} message={completed} activities={[activity]} canControl={false} />);
  expect(screen.queryByRole("list")).toBeNull();
  const toggle = screen.getByRole("button", { name: "执行记录" });
  toggle.focus(); await user.keyboard("{Enter}");
  rerender(<RunActivityPanel {...callbacks} message={completed} activities={[{ ...activity }]} canControl={false} />);
  expect(screen.getAllByRole("listitem")).toHaveLength(2);
  expect(callbacks.onLoadRun).toHaveBeenCalledWith("r");
});

it("工具事件紧凑显示，参数和结果默认折叠，更新结果不自动展开", async () => {
  const user = userEvent.setup();
  const first = { ...activity, tools: [{ ...activity.tools[0], status: "completed", result: "原始结果", error: "" }] };
  const { rerender } = render(<RunActivityPanel {...actions()} message={message} activities={[first]} canControl={false} />);
  expect(screen.getByText("读取文件").closest(".execution-event")).toBeTruthy();
  expect(screen.getByText("参数").closest("details")?.open).toBe(false);
  expect(screen.getByText("结果").closest("details")?.open).toBe(false);
  rerender(<RunActivityPanel {...actions()} message={message} activities={[{ ...first, tools: [{ ...first.tools[0], result: "新结果" }] }]} canControl={false} />);
  expect(screen.getByText("结果").closest("details")?.open).toBe(false);
  await user.click(screen.getByText("参数"));
  expect(screen.getByText(/"path": "demo"/)).toBeTruthy();
  await user.click(screen.getByText("结果"));
  expect(screen.getByText("新结果")).toBeTruthy();
});

it("同一条消息的诊断定位实际失败的运行，不沿用首个运行号", async () => {
  const open = vi.fn();
  const child = { ...activity, run_id: "child", status: "failed", error: { code: "tool_failure", message: "子任务执行失败" } };
  render(<OpenRunDiagnostic.Provider value={open}>
    <RunActivityPanel {...actions()} message={{ ...message, execution: undefined, run_ids: ["r", "child"] }}
      activities={[activity, child]} canControl={false} />
  </OpenRunDiagnostic.Provider>);
  await userEvent.setup().click(screen.getByRole("button", { name: "查看运行诊断" }));
  expect(open).toHaveBeenCalledWith("child");
});

it("多个运行独立分组，旧 tools 可降级；历史审批禁用，当前审批携带原运行 ID", async () => {
  const user = userEvent.setup(), callbacks = actions();
  const legacy = { ...activity, run_id: "child", status: "waiting_approval", steps: undefined, approval_id: "approval", approval_call_id: "c" };
  const { rerender } = render(<RunActivityPanel {...callbacks} message={{ ...message, run_ids: ["r", "child"] }} activities={[activity, legacy]} canControl={false} />);
  expect(within(screen.getByRole("region", { name: "运行过程 r" })).getAllByRole("listitem")).toHaveLength(2);
  expect(within(screen.getByRole("region", { name: "运行过程 child" })).getAllByRole("listitem")).toHaveLength(1);
  expect((screen.getByRole("button", { name: "批准并继续" }) as HTMLButtonElement).disabled).toBe(true);
  rerender(<RunActivityPanel {...callbacks} message={{ ...message, run_ids: ["child"] }} activities={[legacy]} canControl />);
  await user.click(screen.getByRole("button", { name: "批准并继续" }));
  expect(callbacks.onApprove).toHaveBeenCalledWith("child", true);
});

it("放弃在原位二次确认，取消不请求，状态变更取消确认，提交时禁用冲突操作", async () => {
  const user = userEvent.setup(), callbacks = actions();
  const recoverable = { ...activity, status: "recoverable" };
  const current = { ...message, execution: { ...message.execution!, stage: "recoverable" as const } };
  const { rerender } = render(<RunActivityPanel {...callbacks} message={current} activities={[recoverable]} canControl />);
  await user.click(screen.getByRole("button", { name: "放弃本次运行" }));
  expect(callbacks.onAbandon).not.toHaveBeenCalled();
  expect(screen.getByText("放弃后不能恢复；已执行的操作不会撤销。")).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "取消放弃" }));
  expect(callbacks.onAbandon).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "放弃本次运行" }));
  rerender(<RunActivityPanel {...callbacks} message={current} activities={[{ ...activity, status: "running" }]} canControl={false} />);
  expect(screen.queryByRole("button", { name: "确认放弃" })).toBeNull();
  rerender(<RunActivityPanel {...callbacks} message={current} activities={[recoverable]} canControl />);
  await user.click(screen.getByRole("button", { name: "放弃本次运行" }));
  await user.click(screen.getByRole("button", { name: "确认放弃" }));
  expect(callbacks.onAbandon).toHaveBeenCalledExactlyOnceWith("r");
  rerender(<RunActivityPanel {...callbacks} abandoningRunId="r" message={current} activities={[recoverable]} canControl={false} />);
  expect((screen.getByRole("button", { name: "恢复运行" }) as HTMLButtonElement).disabled).toBe(true);
  expect((screen.getByRole("button", { name: "放弃中…" }) as HTMLButtonElement).disabled).toBe(true);
});

it("审批仅匹配指定调用，未知关联禁用批准但保留拒绝和查询", async () => {
  const user = userEvent.setup(), callbacks = actions();
  const old = { ...activity.tools[0], name: "builtin.process.execute", arguments: { command: "旧命令" } };
  const current = { ...old, call_id: "current", arguments: { command: "当前命令" } };
  const approval = { ...activity, status: "waiting_approval", approval_call_id: "current", tools: [old, current], steps: [] };
  const { rerender } = render(<RunActivityPanel {...callbacks} message={message} activities={[approval]} canControl />);
  const card = screen.getByRole("group", { name: "工具审批" });
  expect(within(card).getByText("当前命令")).toBeTruthy();
  expect(within(card).queryByText("旧命令")).toBeNull();
  rerender(<RunActivityPanel {...callbacks} message={message} activities={[{ ...approval, approval_call_id: "missing" }]} canControl />);
  expect((screen.getByRole("button", { name: "批准并继续" }) as HTMLButtonElement).disabled).toBe(true);
  await user.click(screen.getByRole("button", { name: "拒绝" }));
  expect(callbacks.onApprove).toHaveBeenCalledWith("r", false);
  await user.click(screen.getByRole("button", { name: "重新查询审批" }));
  expect(callbacks.onCheckStatus).toHaveBeenCalledWith("r");
});

it("批量预览不可核对时禁用批准，匹配预览后才允许继续", async () => {
  const user = userEvent.setup(), callbacks = actions();
  const batch = { ...activity, status: "waiting_approval", approval_id: "approval-original", approval_call_id: "batch-call",
    tools: [{ ...activity.tools[0], call_id: "batch-call", name: "builtin.assistant.batch.apply", arguments: { request_id: "request-1", expected_version: 2, proposal_hash: "hash-1" } }], steps: [] };
  const preview = { request_id: "request-1", version: 2, hash: "hash-1", items: [] };
  const { rerender } = render(<RunActivityPanel {...callbacks} message={message} activities={[batch]} canControl
    assistantPreviewFor={() => ({ status: "error", preview: null, error: "预览不可用" })} />);
  expect((screen.getByRole("button", { name: "批准并继续" }) as HTMLButtonElement).disabled).toBe(true);
  expect(screen.getByRole("alert").textContent).toContain("预览不可用");
  rerender(<RunActivityPanel {...callbacks} message={message} activities={[batch]} canControl
    assistantPreviewFor={() => ({ status: "loaded", preview, error: "" })} />);
  await user.click(screen.getByRole("button", { name: "批准并继续" }));
  expect(callbacks.onApprove).toHaveBeenCalledExactlyOnceWith("r", true);
});

it.each([
  { name: "builtin.tools.authorize", args: { template: "整理资料" }, title: "本次运行的任务授权范围" },
  { name: "builtin.files.write_text", args: { path: "demo", content_ref: "run/call", append: true }, title: "写入文件（追加模式）" },
])("$name 只采信服务端预览，缺失时保留拒绝和刷新", async ({ name, args, title }) => {
  const user = userEvent.setup(), callbacks = actions();
  const view = (approval_preview?: string) => <RunActivityPanel {...callbacks} message={message} canControl activities={[{
    ...activity, status: "waiting_approval", approval_call_id: "c", steps: [],
    tools: [{ ...activity.tools[0], status: "approval_required", error: "", name, arguments: { ...args, approval_preview: "伪造范围" }, approval_preview }],
  }]} />;
  const { rerender } = render(view());
  const approve = () => screen.getByRole("button", { name: "批准并继续" }) as HTMLButtonElement;
  expect(approve().disabled).toBe(true);
  await user.click(screen.getByRole("button", { name: "重新查询审批" }));
  expect(callbacks.onCheckStatus).toHaveBeenCalledWith("r");
  await user.click(screen.getByRole("button", { name: "拒绝" }));
  expect(callbacks.onApprove).toHaveBeenCalledWith("r", false);
  rerender(view("服务端核验的操作和版本"));
  expect(screen.getByText(title)).toBeTruthy();
  expect(screen.getByText("服务端核验的操作和版本")).toBeTruthy();
  expect(screen.queryByText(/伪造范围/)).toBeNull();
  if ("content_ref" in args) expect(screen.getByText("run/call")).toBeTruthy();
  await user.click(approve());
  expect(callbacks.onApprove).toHaveBeenCalledWith("r", true);
  rerender(view("  "));
  expect(approve().disabled).toBe(true);
});

it("列举模板需有明确的只读参数和服务端预览，缺失的启用参数不能当作列举", async () => {
  const user = userEvent.setup(), callbacks = actions();
  const view = (args: Record<string, unknown>, approval_preview?: string) => <RunActivityPanel
    {...callbacks} message={message} canControl activities={[{
      ...activity, status: "waiting_approval", approval_call_id: "c", steps: [],
      tools: [{ ...activity.tools[0], name: "builtin.tools.authorize", arguments: args, approval_preview }],
    }]} />;
  const { rerender } = render(view({}, "申请模板 reports"));
  const approve = () => screen.getByRole("button", { name: "批准并继续" }) as HTMLButtonElement;
  expect(approve().disabled).toBe(true);
  rerender(view({ template: null }));
  expect(approve().disabled).toBe(true);
  rerender(view({ template: null }, "仅列出可用模板，不会启用任何模板。"));
  expect(screen.getByText("查看可用的任务模板")).toBeTruthy();
  expect(screen.queryByText("本次运行的任务授权范围")).toBeNull();
  await user.click(approve());
  expect(callbacks.onApprove).toHaveBeenCalledExactlyOnceWith("r", true);
});

it.each(["builtin.browser.authorize", "builtin.browser.confirm"])("%s 脱敏后缺少可核对参数时只能拒绝", async (name) => {
  const callbacks = actions(), user = userEvent.setup();
  render(<RunActivityPanel {...callbacks} message={message} canControl activities={[{
    ...activity, status: "waiting_approval", approval_call_id: "c", steps: [],
    tools: [{ ...activity.tools[0], name, arguments: {} }],
  }]} />);
  expect(screen.getByText(/无法核对操作范围/)).toBeTruthy();
  expect((screen.getByRole("button", { name: "批准并继续" }) as HTMLButtonElement).disabled).toBe(true);
  await user.click(screen.getByRole("button", { name: "拒绝" }));
  expect(callbacks.onApprove).toHaveBeenCalledExactlyOnceWith("r", false);
});

it.each([
  { operation: "write_text", args: { path: "demo" } },
  { operation: "write_text", args: { content: "正文" } },
  { operation: "write_text", args: { path: "demo", content: "正文", content_ref: "ref" } },
  { operation: "write_text", args: { path: "demo", content: "正文", append: "false" } },
  { operation: "edit", args: { path: "demo", old_text: "原文" } },
  { operation: "move", args: { path: "demo" } },
  { operation: "copy", args: { destination: "demo" } },
  { operation: "delete", args: { path: " " } },
])("文件操作 $operation 参数不完整或冲突时禁用批准", ({ operation, args }) => {
  const current = { ...activity.tools[0], name: "builtin.files." + operation, arguments: args, approval_preview: "已有预览" };
  render(<RunActivityPanel {...actions()} message={message} activities={[{ ...activity, status: "waiting_approval", approval_call_id: "c", tools: [current], steps: [] }]} canControl />);
  expect((screen.getByRole("button", { name: "批准并继续" }) as HTMLButtonElement).disabled).toBe(true);
});
