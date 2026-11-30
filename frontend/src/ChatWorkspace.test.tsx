import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { ChatWorkspace } from "./ChatWorkspace";
import type { AssistantRunResults, DisplayMessage } from "./types";

const makeSnapshot = (runId: string, title: string): AssistantRunResults => ({
  schema_version: 1, run_id: runId, operations: [], result_sets: [{ id: `${runId}-snapshot`, session_id: "personal-assistant", run_id: runId, call_id: `${runId}-query`, created_at: "", items: [{ id: `${runId}-item`, title, description: "查询内容", status: "pending", version: 1, deadline: null, planning: { kind: "task", event_time: null, scheduled_time: null, time_text: "", related_task_id: null } }] }],
});

const message = (id: string, runId: string, content: string): DisplayMessage => ({ id, role: "assistant", content, created_at: "", run_ids: [runId], execution: { stage: "completed", error: null, statusError: "", submittedText: "" } });

function renderWorkspace(results: AssistantRunResults[], options: { stage?: NonNullable<DisplayMessage["execution"]>["stage"]; assistantMode?: boolean; noExecution?: boolean } = {}) {
  const stage = options.stage || "completed";
  const running = ["recoverable", "waiting_approval", "waiting_delegation"].includes(stage);
  const messages = [message("m1", "r1", "第一次查询完成"), message("m2", "r2", "第二次查询完成")].map((item) => item.id === "m2" ? options.noExecution ? { ...item, execution: undefined } : { ...item, execution: { ...item.execution!, stage } } : item);
  const activitiesByRunId = { r1: { run_id: "r1", status: "completed", approval_id: null, child_run_id: null, tools: [] }, r2: { run_id: "r2", status: stage === "recoverable" ? "recoverable" : stage === "waiting_approval" ? "waiting_approval" : stage === "waiting_delegation" ? "waiting_delegation" : "completed", approval_id: stage === "waiting_approval" ? "approval-2" : null, child_run_id: null, tools: [] } };
  const view = { messages, activitiesByRunId, phase: running ? stage : "idle", activeMessageId: running ? "m2" : null, activity: null, error: "", loading: false, runId: running ? "r2" : null, abandoningRunId: null };
  const control = vi.fn();
  const workspace = { selected: { id: "personal-assistant", title: "个人助理", model: "test", agent_id: "default", created_at: "", updated_at: "", messages: [] }, selectedId: "personal-assistant", view, views: { "personal-assistant": view }, loading: false, isStreaming: () => false, control, abandon: vi.fn(), loadRunActivity: vi.fn(), checkRunStatus: vi.fn() } as never;
  const setDraft = vi.fn();
  const props = { workspace, assistantMode: options.assistantMode ?? true, active: true, ready: true, statusMessage: "", draft: "保留草稿", setDraft, storageFailed: false, theme: "light" as const, onToggleTheme: vi.fn(), onOpenNavigation: vi.fn(), results, resultErrors: [], resultsLoading: false, onRetryResults: vi.fn(), onFocusTask: vi.fn() };
  return { ...render(<ChatWorkspace {...props} />), setDraft, props, control };
}

it("两次查询不打扰主对话，详情手动打开、关闭后保持关闭并保留草稿", () => {
  const first = makeSnapshot("r1", "快照甲");
  const second = makeSnapshot("r2", "快照乙");
  const { rerender, props, setDraft } = renderWorkspace([first]);

  expect(screen.getByText("第一次查询完成")).toBeTruthy();
  expect(screen.getByText("第二次查询完成")).toBeTruthy();
  expect(screen.queryByText("快照甲")).toBeNull();
  expect(screen.queryByText("查询快照")).toBeNull();
  expect(screen.queryByRole("complementary", { name: "事务结果" })).toBeNull();
  expect(screen.getAllByRole("button", { name: "执行记录" })).toHaveLength(2);

  rerender(<ChatWorkspace {...props} results={[first, second]} />);
  expect(screen.queryByText("快照乙")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "事务结果" }));
  const aside = screen.getByRole("complementary", { name: "事务结果" });
  expect(within(aside).getByText("快照甲")).toBeTruthy();
  expect(within(aside).getByText("快照乙")).toBeTruthy();
  expect(within(aside).queryByRole("button", { name: "执行记录" })).toBeNull();
  expect(within(aside).queryByText("第一次查询完成")).toBeNull();
  fireEvent.click(within(aside).getByRole("button", { name: "快照甲" }));
  expect(props.onFocusTask).toHaveBeenCalledWith("r1-item");
  fireEvent.click(within(aside).getByRole("button", { name: "关闭" }));
  expect(screen.queryByText("快照甲")).toBeNull();
  expect(screen.queryByRole("complementary", { name: "事务结果" })).toBeNull();
  expect(setDraft).not.toHaveBeenCalled();
  rerender(<ChatWorkspace {...props} results={[first, second, makeSnapshot("r3", "关闭后新增快照")]}/>);
  expect(screen.queryByText("关闭后新增快照")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "事务结果" }));
  fireEvent.keyDown(window, { key: "Escape" });
  expect(screen.queryByRole("complementary", { name: "事务结果" })).toBeNull();
  expect(document.activeElement).toBe(screen.getByRole("button", { name: "事务结果" }));
});

it("暂停状态可从对应回复的执行记录恢复；普通聊天维持原执行面板", () => {
  const { control } = renderWorkspace([], { stage: "recoverable", noExecution: true });
  expect(screen.queryByRole("complementary", { name: "事务结果" })).toBeNull();
  fireEvent.click(screen.getAllByRole("button", { name: "执行记录" }).at(-1)!);
  fireEvent.click(screen.getByRole("button", { name: "恢复运行" }));
  expect(control).toHaveBeenCalled();

  cleanup();
  renderWorkspace([makeSnapshot("r1", "普通聊天不应显示的快照")], { assistantMode: false });
  expect(screen.queryByRole("button", { name: "事务结果" })).toBeNull();
  expect(screen.queryByText("普通聊天不应显示的快照")).toBeNull();
  expect(screen.getAllByRole("button", { name: "执行记录" }).length).toBeGreaterThan(0);
});

it("历史用户消息显示可读跟进引用，定位只滚动对话容器", () => {
  const { props } = renderWorkspace([]);
  const user: DisplayMessage = { id: "user-1", role: "user", content: "我已经开始准备", created_at: "", reply_to_notification: { notification_id: 42, title: "准备验收", body: "请告知准备进度与阻碍" } };
  const followup = { id: 42, kind: "followup" as const, created_at: "", body: "请告知准备进度与阻碍", task_refs: [], read_at: null, superseded_at: null, delivery_summary: { attempted: 0, accepted: 0, failed: 0, skipped: 0 } };
  const base = props.workspace as { view: { messages: DisplayMessage[] }; views: Record<string, { messages: DisplayMessage[] }> };
  const view = { ...base.view, messages: [user] };
  const workspace = { ...props.workspace as object, view, views: { "personal-assistant": view } } as never;
  const jump = vi.fn();
  const scroll = vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    if (this.classList.contains("conversation")) return new DOMRect(0, 100, 500, 400);
    if (this.id === "followup-message-42") return new DOMRect(0, 350, 300, 50);
    return new DOMRect();
  });
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockImplementation(function (this: HTMLElement) { return this.classList.contains("conversation") ? 400 : 0; });
  cleanup();
  const { rerender } = render(<ChatWorkspace {...props} workspace={workspace} followupMessages={[followup]} onJumpToFollowup={jump} />);
  expect(screen.getAllByText("请告知准备进度与阻碍")).toHaveLength(2);
  fireEvent.click(screen.getByRole("button", { name: "查看跟进：准备验收" }));
  expect(jump).toHaveBeenCalledWith(42);
  rerender(<ChatWorkspace {...props} workspace={workspace} followupMessages={[followup]} targetMessage="followup-message-42" />);
  const conversation = document.querySelector(".conversation") as HTMLElement;
  expect(conversation.scrollTop).toBe(75);
  scroll.mockRestore();
});

it("同一时间的本地用户引用消息保持在助手处理中占位消息之前", () => {
  const { props } = renderWorkspace([]);
  const createdAt = "2026-11-30T02:00:00.000Z";
  const user: DisplayMessage = { id: "local-user-1", role: "user", content: "已经开始准备", created_at: createdAt, reply_to_notification: { notification_id: 42, title: "准备验收", body: "请告知准备进度" } };
  const assistant: DisplayMessage = { id: "local-assistant-1", role: "assistant", content: "", created_at: createdAt, pending: true, execution: { stage: "processing", error: null, statusError: "", submittedText: user.content } };
  const base = props.workspace as { view: { messages: DisplayMessage[] }; views: Record<string, { messages: DisplayMessage[] }> };
  const view = { ...base.view, messages: [user, assistant], phase: "running", activeMessageId: assistant.id };
  const workspace = { ...props.workspace as object, view, views: { "personal-assistant": view } } as never;
  const { container } = render(<ChatWorkspace {...props} workspace={workspace} />);
  const messages = Array.from(container.querySelectorAll(".message-column > .message"));
  expect(messages.map((item) => item.id)).toEqual(["message-local-user-1", "message-local-assistant-1"]);
  expect(within(messages[0] as HTMLElement).getByRole("button", { name: "查看跟进：准备验收" })).toBeTruthy();
});
