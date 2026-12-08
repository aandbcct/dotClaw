import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { expect, it, vi } from "vitest";
import { ConversationPanel } from "./ConversationPanel";
import { ChatWorkspace as OrdinaryChatWorkspace } from "./ChatWorkspace";
import type { ComponentProps } from "react";
import { AssistantWorkspace } from "./AssistantWorkspace";
import type { AssistantRunResults, DisplayMessage, FollowupMessage, FollowupMessagesPage } from "./types";

const assistantHookMock = vi.hoisted(() => vi.fn());
vi.mock("./useAssistantWorkspace", () => ({ useAssistantWorkspace: assistantHookMock }));
const assistantApiMocks = vi.hoisted(() => ({ listAssistantFollowupMessages: vi.fn(), getAssistantFollowupMessage: vi.fn() }));
vi.mock("./api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./api")>()),
  listAssistantFollowupMessages: assistantApiMocks.listAssistantFollowupMessages,
  getAssistantFollowupMessage: assistantApiMocks.getAssistantFollowupMessage,
}));

// 原展示回归改为直接覆盖抽出的共享面板，工作台归属逻辑另测容器。
function PanelHarness(props: ComponentProps<typeof OrdinaryChatWorkspace>) {
  const { workspace, ...rest } = props;
  const view = workspace.view;
  const id = workspace.selectedId;
  return <ConversationPanel {...rest} header={<span>工作台</span>} messages={view.messages} phase={view.phase} activity={view.activity} activitiesByRunId={view.activitiesByRunId} activeMessageId={view.activeMessageId} abandoningRunId={view.abandoningRunId} loading={view.loading} error={view.error} detached={view.detached} busy={false} streaming={false} onSubmit={() => undefined} onStop={() => undefined}
    onLoadRun={(runId) => id && void workspace.loadRunActivity(id, runId)} onCheckStatus={(runId) => id && void workspace.checkRunStatus(id, runId)} onAbandon={(messageId, runId) => id && void workspace.abandon(id, messageId, runId)}
    onControl={(messageId, runId) => { if (id) void workspace.control(id, messageId, runId, async () => undefined); }} />;
}
const makeSnapshot = (runId: string, title: string): AssistantRunResults => ({
  schema_version: 1, run_id: runId, operations: [], result_sets: [{ id: `${runId}-snapshot`, assistant_id: "personal", run_id: runId, call_id: `${runId}-query`, created_at: "", items: [{ id: `${runId}-item`, title, description: "查询内容", status: "pending", version: 1, deadline: null, planning: { kind: "task", event_time: null, scheduled_time: null, time_text: "", related_task_id: null } }] }],
});

const message = (id: string, runId: string, content: string): DisplayMessage => ({ id, role: "assistant", content, created_at: "", run_ids: [runId], execution: { stage: "completed", error: null, statusError: "", submittedText: "" } });

function renderWorkspace(results: AssistantRunResults[], options: { stage?: NonNullable<DisplayMessage["execution"]>["stage"]; assistantMode?: boolean; noExecution?: boolean } = {}) {
  const stage = options.stage || "completed";
  const running = ["recoverable", "waiting_approval", "waiting_delegation"].includes(stage);
  const messages = [message("m1", "r1", "第一次查询完成"), message("m2", "r2", "第二次查询完成")].map((item) => item.id === "m2" ? options.noExecution ? { ...item, execution: undefined } : { ...item, execution: { ...item.execution!, stage } } : item);
  const activitiesByRunId = { r1: { run_id: "r1", status: "completed", approval_id: null, child_run_id: null, tools: [] }, r2: { run_id: "r2", status: stage === "recoverable" ? "recoverable" : stage === "waiting_approval" ? "waiting_approval" : stage === "waiting_delegation" ? "waiting_delegation" : "completed", approval_id: stage === "waiting_approval" ? "approval-2" : null, child_run_id: null, tools: [] } };
  const view = { messages, activitiesByRunId, phase: running ? stage : "idle", activeMessageId: running ? "m2" : null, activity: null, error: "", loading: false, runId: running ? "r2" : null, abandoningRunId: null };
  const control = vi.fn();
  const workspace = { selected: { id: "workbench-fixture", title: "个人助理", model: "test", agent_id: "default", created_at: "", updated_at: "", messages: [] }, selectedId: "workbench-fixture", view, views: { "workbench-fixture": view }, loading: false, isStreaming: () => false, control, abandon: vi.fn(), loadRunActivity: vi.fn(), checkRunStatus: vi.fn() } as never;
  const setDraft = vi.fn();
  const props = { workspace, assistantMode: options.assistantMode ?? true, active: true, ready: true, statusMessage: "", draft: "保留草稿", setDraft, storageFailed: false, theme: "light" as const, onToggleTheme: vi.fn(), onOpenNavigation: vi.fn(), results, resultErrors: [], resultsLoading: false, onRetryResults: vi.fn(), onFocusTask: vi.fn() };
  return { ...render(<PanelHarness {...props} />), setDraft, props, control };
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

  rerender(<PanelHarness {...props} results={[first, second]} />);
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
  rerender(<PanelHarness {...props} results={[first, second, makeSnapshot("r3", "关闭后新增快照")]}/>);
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

it("历史用户消息引用打开跟进侧栏并只滚动侧栏", async () => {
  const { props } = renderWorkspace([]);
  const user: DisplayMessage = { id: "user-1", role: "user", content: "我已经开始准备", created_at: "", reply_to_notification: { notification_id: 42, title: "准备验收", body: "请告知准备进度与阻碍" } };
  const followup = { id: 42, kind: "followup" as const, created_at: "", body: "请告知准备进度与阻碍", task_refs: [], read_at: null, superseded_at: null, delivery_summary: { attempted: 0, accepted: 0, failed: 0, skipped: 0 } };
  const base = props.workspace as { view: { messages: DisplayMessage[] }; views: Record<string, { messages: DisplayMessage[] }> };
  const view = { ...base.view, messages: [user] };
  const workspace = { ...props.workspace as object, view, views: { "workbench-fixture": view } } as never;
  const jump = vi.fn();
  const scroll = vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    if (this.classList.contains("conversation")) return new DOMRect(0, 100, 500, 400);
    if (this.classList.contains("assistant-followups-content")) return new DOMRect(0, 100, 300, 400);
    if (this.id === "followup-message-42") return new DOMRect(0, 350, 300, 50);
    return new DOMRect();
  });
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockImplementation(function (this: HTMLElement) { return this.classList.contains("conversation") ? 400 : 0; });
  cleanup();
  const { rerender } = render(<PanelHarness {...props} workspace={workspace} followupMessages={[followup]} onJumpToFollowup={jump} />);
  expect(screen.getAllByText("请告知准备进度与阻碍")).toHaveLength(1);
  fireEvent.click(screen.getByRole("button", { name: "查看跟进：准备验收" }));
  expect(jump).toHaveBeenCalledWith(42);
  rerender(<PanelHarness {...props} workspace={workspace} followupMessages={[followup]} targetMessage="followup-message-42" />);
  await screen.findByRole("complementary", { name: "事务跟进" });
  expect(within(screen.getByRole("complementary", { name: "事务跟进" })).getByText("请告知准备进度与阻碍")).toBeTruthy();
  await new Promise((resolve) => requestAnimationFrame(() => resolve(undefined)));
  const conversation = document.querySelector(".conversation") as HTMLElement;
  const sidebar = document.querySelector(".assistant-followups-content") as HTMLElement;
  expect(sidebar.scrollTop).toBe(250);
  expect(conversation.scrollTop).toBe(0);
  scroll.mockRestore();
});

it("同一历史引用在通知定位和手机回复关闭后仍可再次打开并定位", async () => {
  Object.defineProperty(window, "matchMedia", { configurable: true, value: vi.fn().mockReturnValue({ matches: true }) });
  const { props } = renderWorkspace([]);
  const user: DisplayMessage = { id: "user-1", role: "user", content: "已投递", created_at: "", reply_to_notification: { notification_id: 42, title: "大疆初面", body: "请反馈进度" } };
  const followup: FollowupMessage = { id: 42, kind: "followup", created_at: "", body: "请反馈进度", task_refs: [{ id: "task-1", title: "大疆初面" }], read_at: null, superseded_at: null, delivery_summary: { attempted: 0, accepted: 1, failed: 0, skipped: 0 } };
  const base = props.workspace as { view: { messages: DisplayMessage[] }; views: Record<string, { messages: DisplayMessage[] }> };
  const view = { ...base.view, messages: [user] };
  const workspace = { ...props.workspace as object, view, views: { "workbench-fixture": view } } as never;
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    if (this.classList.contains("conversation") || this.classList.contains("assistant-followups-content")) return new DOMRect(0, 100, 400, 400);
    if (this.id === "followup-message-42") return new DOMRect(0, 350, 300, 50);
    return new DOMRect();
  });
  function Harness() {
    const [target, setTarget] = useState<string | null>("followup-message-42");
    const [reference, setReference] = useState<{ notificationId: number; title: string; body: string } | null>({ notificationId: 42, title: "大疆初面", body: "请反馈进度" });
    return <PanelHarness {...props} workspace={workspace} followupMessages={[followup]} targetMessage={target}
      onTargetMessageHandled={() => setTarget(null)} onJumpToFollowup={(id) => setTarget(`followup-message-${id}`)}
      replyReference={reference} onClearReplyReference={() => setReference(null)}
      onReplyToFollowup={(notificationId, title) => setReference({ notificationId, title, body: followup.body })} />;
  }
  cleanup();
  render(<Harness />);
  const sidebar = await screen.findByRole("complementary", { name: "事务跟进" });
  expect((sidebar.querySelector(".assistant-followups-content") as HTMLElement).scrollTop).toBe(250);
  fireEvent.click(within(sidebar).getByRole("button", { name: "回复这条跟进" }));
  expect(screen.queryByRole("complementary", { name: "事务跟进" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "清除" }));
  fireEvent.click(screen.getByRole("button", { name: "查看跟进：大疆初面" }));
  const reopened = await screen.findByRole("complementary", { name: "事务跟进" });
  expect((reopened.querySelector(".assistant-followups-content") as HTMLElement).scrollTop).toBe(250);
});

it("AssistantWorkspace通知定位后，手机回复收起并清引用后可从历史引用再次打开", async () => {
  let narrow = true;
  Object.defineProperty(window, "matchMedia", { configurable: true, value: vi.fn().mockImplementation(() => ({ matches: narrow })) });
  const followup: FollowupMessage = { id: 4, kind: "followup", created_at: "", body: "请反馈进度", task_refs: [{ id: "task-1", title: "大疆初面" }], read_at: null, superseded_at: null, delivery_summary: { attempted: 0, accepted: 1, failed: 0, skipped: 0 } };
  assistantApiMocks.listAssistantFollowupMessages.mockResolvedValue({ items: [followup], next_after_id: null, next_before_id: null } satisfies FollowupMessagesPage);
  assistantApiMocks.getAssistantFollowupMessage.mockResolvedValue(followup);
  const user: DisplayMessage = { id: "user-4", role: "user", content: "已收到", created_at: "", reply_to_notification: { notification_id: 4, title: "大疆初面", body: "请反馈进度" } };
  const view = { messages: [user], activitiesByRunId: {}, phase: "idle", activeMessageId: null, activity: null, error: "", loading: false, runId: null, abandoningRunId: null };
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    if (this.classList.contains("conversation") || this.classList.contains("assistant-followups-content")) return new DOMRect(0, 100, 390, 400);
    if (this.id === "followup-message-4") return new DOMRect(0, 350, 300, 50);
    return new DOMRect();
  });
  assistantHookMock.mockReturnValue({ state: { model_id: "test", current_episode: null, organizing: { pending: 0, failed: 0, index_failed_turn_ids: [], index_failed_count: 0, failed_batch_ids: [], running_batch_id: null, blocked_batch_id: null } }, messages: [user], activities: {}, activity: null, activeMessageId: null, phase: "idle", loading: false, error: "", pending: null, before: null, busy: false, streaming: false, loadRun: vi.fn() });
  render(<AssistantWorkspace onOpenWork={vi.fn()} active theme="light" onToggleTheme={vi.fn()} onOpenNavigation={vi.fn()} onFocusTask={vi.fn()} onOperationsCommitted={vi.fn()} targetNotificationId={4} />);
  const sidebar = await screen.findByRole("complementary", { name: "事务跟进" });
  fireEvent.click(await within(sidebar).findByRole("button", { name: "回复这条跟进" }));
  await waitFor(() => expect(screen.queryByRole("complementary", { name: "事务跟进" })).toBeNull());
  narrow = false;
  fireEvent.click(screen.getByRole("button", { name: "清除" }));
  fireEvent.click(screen.getByRole("button", { name: "查看跟进：大疆初面" }));
  const reopened = await screen.findByRole("complementary", { name: "事务跟进" });
  expect(screen.getByRole("button", { name: "事务跟进" }).getAttribute("aria-expanded")).toBe("true");
  expect((reopened.querySelector(".assistant-followups-content") as HTMLElement).scrollTop).toBe(250);
  expect(screen.queryByRole("status", { name: "回复跟进：大疆初面" })).toBeNull();
});

it("侧栏回复跟进会选择引用并把焦点交给输入框", async () => {
  Object.defineProperty(window, "matchMedia", { configurable: true, value: vi.fn().mockReturnValue({ matches: true }) });
  const { props } = renderWorkspace([]);
  const followup: FollowupMessage = { id: 42, kind: "followup", created_at: "", body: "请告知进度", task_refs: [{ id: "task-1", title: "准备验收" }], read_at: null, superseded_at: null, delivery_summary: { attempted: 0, accepted: 1, failed: 0, skipped: 0 } };
  const onReplyToFollowup = vi.fn();
  cleanup();
  render(<PanelHarness {...props} followupMessages={[followup]} onReplyToFollowup={onReplyToFollowup} />);
  const conversation = document.querySelector(".conversation") as HTMLElement;
  Object.defineProperty(conversation, "scrollHeight", { configurable: true, value: 1200 });
  conversation.scrollTop = 20;
  fireEvent.click(screen.getByRole("button", { name: "事务跟进" }));
  fireEvent.click(screen.getByRole("button", { name: "回复这条跟进" }));
  await new Promise((resolve) => requestAnimationFrame(() => resolve(undefined)));
  expect(onReplyToFollowup).toHaveBeenCalledWith(42, "准备验收");
  expect(screen.queryByRole("complementary", { name: "事务跟进" })).toBeNull();
  expect(conversation.scrollTop).toBe(1200);
  expect(document.activeElement).toBe(screen.getByLabelText("输入助理消息"));
});

it("同一时间的本地用户引用消息保持在助手处理中占位消息之前", () => {
  const { props } = renderWorkspace([]);
  const createdAt = "2026-11-30T02:00:00.000Z";
  const user: DisplayMessage = { id: "local-user-1", role: "user", content: "已经开始准备", created_at: createdAt, reply_to_notification: { notification_id: 42, title: "准备验收", body: "请告知准备进度" } };
  const assistant: DisplayMessage = { id: "local-assistant-1", role: "assistant", content: "", created_at: createdAt, pending: true, execution: { stage: "processing", error: null, statusError: "", submittedText: user.content } };
  const base = props.workspace as { view: { messages: DisplayMessage[] }; views: Record<string, { messages: DisplayMessage[] }> };
  const view = { ...base.view, messages: [user, assistant], phase: "running", activeMessageId: assistant.id };
  const workspace = { ...props.workspace as object, view, views: { "workbench-fixture": view } } as never;
  const { container } = render(<PanelHarness {...props} workspace={workspace} />);
  const messages = Array.from(container.querySelectorAll(".message-column > .message"));
  expect(messages.map((item) => item.id)).toEqual(["message-local-user-1", "message-local-assistant-1"]);
  expect(within(messages[0] as HTMLElement).getByRole("button", { name: "查看跟进：准备验收" })).toBeTruthy();
});
