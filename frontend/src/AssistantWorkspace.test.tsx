import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { AssistantWorkspace } from "./AssistantWorkspace";
import type { FollowupMessage, FollowupMessagesPage } from "./types";

const mocks = vi.hoisted(() => ({ listAssistantFollowupMessages: vi.fn(), getAssistantFollowupMessage: vi.fn(), workspace: vi.fn() }));

vi.mock("./api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./api")>()),
  listAssistantFollowupMessages: mocks.listAssistantFollowupMessages,
  getAssistantFollowupMessage: mocks.getAssistantFollowupMessage,
}));
vi.mock("./ConversationPanel", () => ({
  ConversationPanel: ({ inputReference, followupMessages, onLoadOlderFollowups, onJumpToFollowup, externalError, targetMessage, replyReference }: {
    inputReference?: React.ReactNode;
    followupMessages: FollowupMessage[];
    onLoadOlderFollowups: () => void;
    onJumpToFollowup: (notificationId: number) => void;
    externalError: string;
    targetMessage: string | null;
    replyReference: { notificationId: number } | null;
  }) => <div>
    {inputReference}
    <output data-testid="followup-ids">{followupMessages.map((item) => item.id).join(",")}</output>
    <output data-testid="target-message">{targetMessage}</output>
    <output data-testid="reply-reference">{replyReference?.notificationId}</output>
    <button onClick={() => onJumpToFollowup(7)}>查看历史跟进 7</button>
    <button onClick={onLoadOlderFollowups}>更早</button>
    {externalError && <p role="alert">{externalError}</p>}
  </div>,
}));
vi.mock("./useAssistantWorkspace", () => ({ useAssistantWorkspace: () => ({ state: null, messages: [], activities: {}, activeMessageId: null, activity: null, phase: "idle", loading: false, error: "", busy: false, streaming: false, detached: false, pending: null, abandoningRunId: null, before: null, refresh: vi.fn(), send: vi.fn(), loadRun: vi.fn(), stop: vi.fn(), abandon: vi.fn(), control: vi.fn(), ...mocks.workspace() }) }));
vi.mock("./useAssistantResults", () => ({ useAssistantResults: () => ({ results: {}, errors: {}, loading: false, refreshRun: vi.fn(), previewFor: vi.fn(), retryPreview: vi.fn() }) }));

afterEach(() => {
  mocks.listAssistantFollowupMessages.mockReset(); mocks.getAssistantFollowupMessage.mockReset(); mocks.workspace.mockReset();
  vi.unstubAllGlobals();
  localStorage.removeItem("dotclaw.drafts");
});

function item(id: number): FollowupMessage {
  return { id, kind: "followup", created_at: "2026-11-27T08:00:00Z", body: `跟进 ${id}`, task_refs: [{ id: "task-1", title: "验收事务" }], read_at: null, superseded_at: null, delivery_summary: { attempted: 0, accepted: 0, failed: 0, skipped: 0 } };
}

function page(items: FollowupMessage[], nextBefore: number | null): FollowupMessagesPage {
  return { items, next_after_id: null, next_before_id: nextBefore };
}

it("丢失手机后按原轮次恢复，不重建输入或清除电脑两侧的文字草稿", async () => {
  const drafts = { "assistant:personal": "截图核对结果，尚未发送", chat: "普通会话附件引用" };
  localStorage.setItem("dotclaw.drafts", JSON.stringify(drafts));
  const refresh = vi.fn();
  const send = vi.fn();
  mocks.workspace.mockReturnValue({
    state: { active_turn: { id: "original", can_retry_mobile: true, run_id: "run-4", user_message_id: "m",
      accepted_at: "2026-11-27T08:00:00Z", phase: "preparing", error_code: "prepare_failed" } },
    messages: [{ role: "user", id: "m", content: "帮我准备出差材料" }], refresh, busy: true, send,
  });
  mocks.listAssistantFollowupMessages.mockResolvedValue(page([], null));
  const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({ phase: "active" })));
  vi.stubGlobal("fetch", fetch);
  render(<AssistantWorkspace active={false} onOpenWork={vi.fn()} theme="light" notificationRevision={0}
    onToggleTheme={vi.fn()} onOpenNavigation={vi.fn()} onFocusTask={vi.fn()} onOperationsCommitted={vi.fn()} />);
  expect(await screen.findByText(/帮我准备出差材料/)).toBeTruthy();
  expect(fetch).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "继续这次请求" }));
  await waitFor(() => expect(refresh).toHaveBeenCalledTimes(1));
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch).toHaveBeenCalledWith("/api/v1/mobile-admin/turns/original/retry-prepare", expect.objectContaining({
    method: "POST", body: JSON.stringify({ run_id: "run-4" }),
  }));
  expect(send).not.toHaveBeenCalled();
  expect(JSON.parse(localStorage.getItem("dotclaw.drafts")!)).toEqual(drafts);
});

it.each([
  ["turn", "turn-a", "整理邀请函"],
  ["episode", "episode-b", "核对下月行程"],
])("没有本页缓存时也能区分相同指令引用的历史目标 %s", async (kind, id, label) => {
  mocks.workspace.mockReturnValue({
    state: { active_turn: { id: "original", can_retry_mobile: true, run_id: "run-4", user_message_id: "m",
      mobile_continue: { kind, id, label, at: "2026-11-26T09:00:00Z" },
      accepted_at: "2026-11-27T08:00:00Z", phase: "preparing", error_code: "prepare_failed" } },
    messages: [{ role: "user", id: "m", content: "按上次的办" }], busy: true,
  });
  mocks.listAssistantFollowupMessages.mockResolvedValue(page([], null));
  render(<AssistantWorkspace active={false} onOpenWork={vi.fn()} theme="light" notificationRevision={0}
    onToggleTheme={vi.fn()} onOpenNavigation={vi.fn()} onFocusTask={vi.fn()} onOperationsCommitted={vi.fn()} />);
  expect(screen.getByText(/按上次的办/)).toBeTruthy();
  expect(screen.getByText(new RegExp(label))).toBeTruthy();
  expect(screen.getByText(new RegExp(id))).toBeTruthy();
});

it("同步超过两页的新增跟进，失败重试仍从已消费游标继续且不漏项", async () => {
  let failFirstIncrement = true;
  mocks.listAssistantFollowupMessages.mockImplementation(async ({ after_id, limit }: { after_id?: number; limit: number }) => {
    if (after_id === undefined) return page(Array.from({ length: 50 }, (_, index) => item(index + 51)), 50);
    if (after_id === 100 && failFirstIncrement) {
      failFirstIncrement = false;
      throw new Error("增量暂时失败");
    }
    const start = after_id + 1;
    return page(Array.from({ length: Math.min(limit, 225 - start + 1) }, (_, index) => item(start + index)), null);
  });
  const props = {
    onOpenWork: vi.fn(),
    active: false,
    theme: "light" as const,
    onToggleTheme: vi.fn(),
    onOpenNavigation: vi.fn(),
    onFocusTask: vi.fn(),
    onOperationsCommitted: vi.fn(),
  };
  const { rerender } = render(<AssistantWorkspace {...props} notificationRevision={0} />);
  await waitFor(() => expect(screen.getByTestId("followup-ids").textContent).toContain("100"));

  rerender(<AssistantWorkspace {...props} notificationRevision={1} />);
  await screen.findByRole("alert");
  expect(mocks.listAssistantFollowupMessages.mock.calls.filter(([query]) => query.after_id !== undefined).map(([query]) => query.after_id)).toEqual([100]);

  rerender(<AssistantWorkspace {...props} notificationRevision={2} />);
  await waitFor(() => expect(screen.getByTestId("followup-ids").textContent).toContain("225"));
  expect(mocks.listAssistantFollowupMessages.mock.calls.filter(([query]) => query.after_id !== undefined).map(([query]) => query.after_id)).toEqual([100, 100, 150, 200]);
  expect(screen.getByTestId("followup-ids").textContent?.split(",")).toHaveLength(175);
  expect(screen.getByTestId("followup-ids").textContent?.split(",").map(Number)).toEqual(Array.from({ length: 175 }, (_, index) => index + 51));
});

it("深链接仅精确读取未加载跟进，且使用目标跟进作为回复引用", async () => {
  mocks.listAssistantFollowupMessages.mockResolvedValue(page([item(51)], 50));
  mocks.getAssistantFollowupMessage.mockResolvedValue(item(7));
  const props = { onOpenWork: vi.fn(), active: false, theme: "light" as const, onToggleTheme: vi.fn(), onOpenNavigation: vi.fn(), onFocusTask: vi.fn(), onOperationsCommitted: vi.fn() };
  const { rerender } = render(<AssistantWorkspace {...props} />);
  await waitFor(() => expect(screen.getByTestId("followup-ids").textContent).toContain("51"));
  rerender(<AssistantWorkspace {...props} targetNotificationId={51} />);
  await waitFor(() => expect(screen.getByTestId("reply-reference").textContent).toBe("51"));
  expect(mocks.getAssistantFollowupMessage).not.toHaveBeenCalled();
  rerender(<AssistantWorkspace {...props} targetNotificationId={7} />);
  await waitFor(() => expect(screen.getByTestId("reply-reference").textContent).toBe("7"));
  expect(mocks.getAssistantFollowupMessage).toHaveBeenCalledExactlyOnceWith(7);
  expect(screen.getByTestId("target-message").textContent).toBe("followup-message-7");
});

it("桌面通知只定位跟进，不把正在起草的回复改给另一条消息", async () => {
  mocks.listAssistantFollowupMessages.mockResolvedValue(page([item(51)], 50));
  mocks.getAssistantFollowupMessage.mockResolvedValue(item(7));
  const props = { onOpenWork: vi.fn(), active: true, theme: "dark" as const, onToggleTheme: vi.fn(), onOpenNavigation: vi.fn(), onFocusTask: vi.fn(), onOperationsCommitted: vi.fn() };
  const { rerender } = render(<AssistantWorkspace {...props} />);
  await waitFor(() => expect(screen.getByTestId("followup-ids").textContent).toContain("51"));
  rerender(<AssistantWorkspace {...props} targetNotificationId={51} />);
  await waitFor(() => expect(screen.getByTestId("reply-reference").textContent).toBe("51"));
  rerender(<AssistantWorkspace {...props} locateNotificationId={7} />);
  await waitFor(() => expect(screen.getByTestId("followup-ids").textContent).toContain("7"));
  expect(screen.getByTestId("reply-reference").textContent).toBe("51");
  expect(screen.getByTestId("target-message").textContent).toBe("followup-message-7");
});

it("历史引用精确补载未见跟进供查看，不选择composer引用", async () => {
  mocks.listAssistantFollowupMessages.mockResolvedValue(page([item(51)], 50));
  mocks.getAssistantFollowupMessage.mockResolvedValue(item(7));
  const props = { onOpenWork: vi.fn(), active: false, theme: "light" as const, onToggleTheme: vi.fn(), onOpenNavigation: vi.fn(), onFocusTask: vi.fn(), onOperationsCommitted: vi.fn() };
  render(<AssistantWorkspace {...props} />);
  await waitFor(() => expect(screen.getByTestId("followup-ids").textContent).toContain("51"));
  fireEvent.click(screen.getByRole("button", { name: "查看历史跟进 7" }));
  await waitFor(() => expect(screen.getByTestId("followup-ids").textContent).toContain("7"));
  expect(mocks.getAssistantFollowupMessage).toHaveBeenCalledExactlyOnceWith(7);
  expect(screen.getByTestId("target-message").textContent).toBe("followup-message-7");
  expect(screen.getByTestId("reply-reference").textContent).toBe("");
});


it("旧跟进读取失败不会清除后来通知的定位与回复引用", async () => {
  mocks.listAssistantFollowupMessages.mockResolvedValue(page([item(51)], null));
  let fail!: (reason: Error) => void;
  mocks.getAssistantFollowupMessage.mockImplementationOnce(() => new Promise((_resolve, reject) => { fail = reject; }));
  const props = { onOpenWork: vi.fn(), active: false, theme: "light" as const, onToggleTheme: vi.fn(), onOpenNavigation: vi.fn(), onFocusTask: vi.fn(), onOperationsCommitted: vi.fn() };
  const { rerender } = render(<AssistantWorkspace {...props} />);
  await waitFor(() => expect(screen.getByTestId("followup-ids").textContent).toContain("51"));
  fireEvent.click(screen.getByRole("button", { name: "查看历史跟进 7" }));
  rerender(<AssistantWorkspace {...props} targetNotificationId={51} />);
  await waitFor(() => expect(screen.getByTestId("reply-reference").textContent).toBe("51"));
  fail(new Error("旧请求失败"));
  await waitFor(() => expect(screen.getByTestId("target-message").textContent).toBe("followup-message-51"));
  expect(screen.queryByText("旧请求失败")).toBeNull();
});

it.each(["available", "unavailable"] as const)("深链引用不依赖事务成员，原始依据为 %s", async (basis) => {
  const direct = { ...item(7), task_refs: [], can_reply: true, basis_status: basis, check_id: basis === "available" ? "check" : null };
  mocks.listAssistantFollowupMessages.mockResolvedValue(page([], null));
  mocks.getAssistantFollowupMessage.mockResolvedValue(direct);
  const props = { onOpenWork: vi.fn(), active: false, theme: "light" as const, onToggleTheme: vi.fn(),
    onOpenNavigation: vi.fn(), onFocusTask: vi.fn(), onOperationsCommitted: vi.fn() };
  render(<AssistantWorkspace {...props} targetNotificationId={7} />);
  await waitFor(() => expect(screen.getByTestId("reply-reference").textContent).toBe("7"));
  expect(screen.queryByRole("alert")).toBeNull();
});
