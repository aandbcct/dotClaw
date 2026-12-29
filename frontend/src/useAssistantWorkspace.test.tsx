import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { useAssistantWorkspace } from "./useAssistantWorkspace";
import { ApiError } from "./api";
import type { AssistantMessageRequest, AssistantState, AssistantTurn, StreamEvent, RunActivity } from "./types";

const api = vi.hoisted(() => ({ state: vi.fn(), turns: vi.fn(), submit: vi.fn(), watch: vi.fn(), activity: vi.fn() }));
vi.mock("./api", async (original) => ({ ...(await original<typeof import("./api")>()), getAssistantState: api.state, getAssistantTurns: api.turns, submitAssistantMessage: api.submit, watchRunActivity: api.watch, getAssistantRunActivity: api.activity }));
const episode = (id: string) => ({ id, title: id, title_kind: "fallback" as const, started_at: "2030-01-01T00:00:00Z", last_finished_at: null, closed_at: null, revision: 1, turn_count: 1 });
const state = (id: string | null): AssistantState => ({ current_episode: id ? episode(id) : null, episode_idle_remaining_ms: null, active_turn: null, focus: null, model_id: "chat", organizing: { pending: 0, failed: 0, failed_batch_ids: [], running_batch_id: null, index_failed_turn_ids: [], index_failed_count: 0, blocked_batch_id: null, blocked_reason: null } });
const turn = (id: string, episodeId: string): AssistantTurn => ({ id, seq: 1, episode_id: episodeId, user_message_id: `u-${id}`, user_text: id, assistant_text: "已保存原文", accepted_at: "2030-01-01T00:00:00Z", finished_at: "2030-01-01T00:00:01Z", run_id: `r-${id}`, phase: "ended", outcome: "completed", error_code: null, error_message: null, fragment_state: "ready", reply_to_notification: null, work_refs: [] });
beforeEach(() => {
  sessionStorage.clear(); api.state.mockResolvedValue(state(null)); api.turns.mockResolvedValue({ items: [], next_cursor: null });
  api.watch.mockImplementation((_session, _run, _callback, signal: AbortSignal) => new Promise<void>((resolve) => signal.addEventListener("abort", () => resolve(), { once: true })));
  api.activity.mockResolvedValue({ run_id: "run-1", status: "running", tools: [], approval_id: null, child_run_id: null });
});
afterEach(() => { vi.useRealTimers(); vi.clearAllMocks(); sessionStorage.clear(); });

it("来源变化先遮蔽旧回答再取回当前权限投影", async () => {
  api.state.mockResolvedValue(state("first"));
  const saved = { ...turn("one", "first"), requires_recheck: true };
  api.turns.mockResolvedValue({ items: [saved], next_cursor: null });
  const { result } = renderHook(() => useAssistantWorkspace());
  await waitFor(() => expect(result.current.messages[1]?.content).toBe("已保存原文"));
  api.turns.mockResolvedValue({ items: [{ ...saved, assistant_text: "不可用" }], next_cursor: null });
  act(() => { window.dispatchEvent(new Event("dotclaw:source-change")); });
  expect(result.current.messages[1].content).toBe("正在核实回答依据");
  await waitFor(() => expect(result.current.messages[1].content).toBe("不可用"));
});

it("停留页面到达空闲边界时自动回到空白入口，刷新不再读取旧原文", async () => {
  vi.useFakeTimers();
  api.state.mockResolvedValueOnce({ ...state("old"), episode_idle_remaining_ms: 1000 });
  api.turns.mockResolvedValue({ items: [turn("old-turn", "old")], next_cursor: 10 });
  const { result } = renderHook(() => useAssistantWorkspace());
  await act(() => vi.advanceTimersByTimeAsync(0));
  await act(() => vi.advanceTimersByTimeAsync(999));
  expect(result.current.messages[0].content).toBe("old-turn");
  await act(() => vi.advanceTimersByTimeAsync(1));
  expect(result.current.state?.current_episode).toBeNull();
  expect(result.current.messages).toEqual([]);
  expect(result.current.before).toBeNull();
  expect(result.current.busy).toBe(false);
  expect(api.turns).toHaveBeenCalledTimes(1);
  expect(api.submit).not.toHaveBeenCalled();
});

it("空闲到点时其他页面已接续并等待审批，保留当前会话和审批入口", async () => {
  vi.useFakeTimers();
  const active = { ...turn("pending", "old"), phase: "active" as const, finished_at: null, outcome: null, assistant_text: null };
  api.state.mockResolvedValueOnce({ ...state("old"), episode_idle_remaining_ms: 1000 })
    .mockResolvedValue({ ...state("old"), active_turn: active });
  api.turns.mockResolvedValueOnce({ items: [turn("old-turn", "old")], next_cursor: null })
    .mockResolvedValue({ items: [active], next_cursor: null });
  api.activity.mockResolvedValue({ run_id: active.run_id, status: "waiting_approval", approval_id: "approve", tools: [] });
  const { result } = renderHook(() => useAssistantWorkspace());
  await act(() => vi.advanceTimersByTimeAsync(0));
  await act(() => vi.advanceTimersByTimeAsync(1000));
  expect(result.current.state?.current_episode?.id).toBe("old");
  expect(result.current.activity?.approval_id).toBe("approve");
  expect(result.current.phase).toBe("suspended");
  expect(result.current.busy).toBe(true);
});

it("切回助理页面时立即核对过期状态，无需等待轮询或发送消息", async () => {
  api.state.mockResolvedValue(state("old"));
  api.turns.mockResolvedValue({ items: [turn("old-turn", "old")], next_cursor: null });
  const { result, rerender } = renderHook((active) => useAssistantWorkspace(active), { initialProps: true });
  await waitFor(() => expect(result.current.messages).toHaveLength(2));
  rerender(false);
  api.state.mockResolvedValue(state(null));
  await act(async () => rerender(true));
  expect(result.current.messages).toEqual([]);
  expect(result.current.state?.current_episode).toBeNull();
});

it("503后保留完整正文和client ID，显式重试只重发相同请求", async () => {
  api.submit.mockRejectedValueOnce(new ApiError("prepare失败", "prepare_failed", 503));
  api.submit.mockImplementationOnce(async (_request: AssistantMessageRequest, callback: (event: StreamEvent) => void) => {
    callback({ event: "run.accepted", data: { episode_id: "ep-1", turn_id: "t-1", user_message_id: "u-1", run_id: "run-1", duplicate: true, phase: "active" } });
  });
  const { result } = renderHook(() => useAssistantWorkspace());
  await waitFor(() => expect(result.current.loading).toBe(false));
  await act(() => result.current.send("继续旧事项", 42, { kind: "topic", id: "topic-1" }));
  expect(result.current.pending?.content).toBe("继续旧事项");
  expect(result.current.error).toBe("prepare失败");
  const frozen = result.current.pending;
  await act(() => result.current.send("不能绕过重试"));
  expect(api.submit).toHaveBeenCalledTimes(1);
  await act(() => result.current.retry());
  expect(api.submit.mock.calls[0][0]).toEqual(frozen);
  expect(api.submit.mock.calls[1][0]).toEqual(frozen);
  expect(result.current.pending).toBeNull();
});

it("刷新切到新段只显示新段原文，旧段不混入当前消息", async () => {
  api.state.mockResolvedValue(state("old")); api.turns.mockResolvedValue({ items: [turn("old-turn", "old")], next_cursor: null });
  const { result } = renderHook(() => useAssistantWorkspace());
  await waitFor(() => expect(result.current.messages.some((message) => message.content === "old-turn")).toBe(true));
  api.state.mockResolvedValue(state("new")); api.turns.mockResolvedValue({ items: [turn("new-turn", "new")], next_cursor: null });
  await act(() => result.current.refresh());
  expect(result.current.messages.some((message) => message.content === "old-turn")).toBe(false);
  expect(result.current.messages.some((message) => message.content === "new-turn")).toBe(true);
});

it("已知400拒绝保留错误并允许更正正文", async () => {
  api.submit.mockRejectedValueOnce(new ApiError("通知引用不存在", "invalid_reference", 400));
  const { result } = renderHook(() => useAssistantWorkspace());
  await waitFor(() => expect(result.current.loading).toBe(false));
  await act(() => result.current.send("消息", 42));
  expect(result.current.pending).toBeNull(); expect(result.current.error).toBe("通知引用不存在"); expect(result.current.busy).toBe(false);
});


it("观察终态后迟到的运行中快照不能撤回原文或解锁状态", async () => {
  const saved = turn("live", "episode-live");
  const active = { ...saved, phase: "active" as const, outcome: null, assistant_text: null, finished_at: null };
  api.state.mockResolvedValue({ ...state("episode-live"), active_turn: active });
  api.turns.mockResolvedValue({ items: [active], next_cursor: null });
  api.activity.mockResolvedValue({ run_id: saved.run_id, status: "running", tools: [], approval_id: null, child_run_id: null, generation: "g1", event_sequence: 1, control_revision: 0 });
  let snapshot: ((value: RunActivity) => void) | undefined;
  api.watch.mockImplementation((_session, _run, callback: (value: RunActivity) => void, signal: AbortSignal) => {
    snapshot = callback;
    return new Promise<void>((resolve) => signal.addEventListener("abort", () => resolve(), { once: true }));
  });
  const { result } = renderHook(() => useAssistantWorkspace());
  await waitFor(() => expect(snapshot).toBeDefined());
  api.state.mockResolvedValue(state("episode-live")); api.turns.mockResolvedValue({ items: [saved], next_cursor: null });
  await act(async () => snapshot!({ run_id: saved.run_id, status: "completed", tools: [], approval_id: null, child_run_id: null, generation: "g1", event_sequence: 2, control_revision: 0 }));
  await waitFor(() => expect(result.current.busy).toBe(false));
  act(() => snapshot!({ run_id: saved.run_id, status: "running", tools: [], approval_id: null, child_run_id: null, generation: "g1", event_sequence: 1, control_revision: 0 }));
  expect(result.current.phase).toBe("completed");
  expect(result.current.messages.some((message) => message.content === "已保存原文")).toBe(true);
  api.state.mockResolvedValue(state(null));
  await act(() => result.current.refresh());
  expect(result.current.activity).toBeNull();
  expect(result.current.phase).toBe("idle");
  expect(result.current.messages).toEqual([]);
});


it("接收后state读取失败仍由真实运行占用入口，不能用新ID再发", async () => {
  api.submit.mockImplementationOnce(async (_request: AssistantMessageRequest, callback: (event: StreamEvent) => void) => {
    api.state.mockRejectedValue(new Error("state暂时不可用"));
    callback({ event: "run.accepted", data: { episode_id: "ep-1", turn_id: "t-1", user_message_id: "u-1", run_id: "run-1", duplicate: false, phase: "active" } });
  });
  const { result } = renderHook(() => useAssistantWorkspace());
  await waitFor(() => expect(result.current.loading).toBe(false));
  await act(() => result.current.send("已接受的工作"));
  expect(result.current.pending).toBeNull(); expect(result.current.busy).toBe(true);
  await act(() => result.current.send("另一条工作"));
  expect(api.submit).toHaveBeenCalledTimes(1);
});

it("409忙状态保留原client ID和通知引用供显式重试", async () => {
  api.submit.mockRejectedValue(new ApiError("已有前台运行", "request_conflict", 409));
  const { result } = renderHook(() => useAssistantWorkspace());
  await waitFor(() => expect(result.current.loading).toBe(false));
  await act(() => result.current.send("原文", 42));
  const original = result.current.pending;
  expect(original?.reply_to_notification_id).toBe(42);
  expect(JSON.parse(sessionStorage.getItem("dotclaw.assistant.pending-request.v1")!)).toEqual(original);
  await act(() => result.current.retry());
  expect(api.submit.mock.calls[1][0]).toEqual(original);
});

it("本段更早原文只领取一次，刷新最新页不会把游标或已加载内容退回", async () => {
  const current = { ...turn("current", "ep"), seq: 100 };
  api.state.mockResolvedValue(state("ep")); api.turns.mockResolvedValue({ items: [current], next_cursor: 100 });
  const { result } = renderHook(() => useAssistantWorkspace());
  await waitFor(() => expect(result.current.before).toBe(100));
  let finish!: (value: { items: AssistantTurn[]; next_cursor: number }) => void;
  api.turns.mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }));
  let first!: Promise<void>, duplicate!: Promise<void>;
  act(() => { first = result.current.older(); duplicate = result.current.older(); });
  expect(api.turns).toHaveBeenCalledTimes(2);
  await act(async () => { finish({ items: [{ ...turn("older", "ep"), seq: 50 }], next_cursor: 50 }); await first; await duplicate; });
  api.turns.mockResolvedValue({ items: [{ ...turn("newest", "ep"), seq: 101 }], next_cursor: 72 });
  await act(() => result.current.refresh());
  expect(result.current.before).toBe(50);
  expect(result.current.messages.some((message) => message.content === "older")).toBe(true);
});

it("终态事件之后的晚到文本不能追加到已确认回答", async () => {
  const active = { ...turn("terminal", "ep"), run_id: "run-1", phase: "active" as const, assistant_text: null, outcome: null, finished_at: null };
  api.state.mockResolvedValue({ ...state("ep"), active_turn: active }); api.turns.mockResolvedValue({ items: [active], next_cursor: null });
  // 该用例仅核对终态后的正文；先恢复空入口以允许发送。
  api.state.mockResolvedValueOnce(state(null));
  api.submit.mockImplementationOnce(async (_request: AssistantMessageRequest, callback: (event: StreamEvent) => void) => {
    callback({ event: "run.accepted", data: { episode_id: "ep", turn_id: "terminal", user_message_id: active.user_message_id, run_id: "run-1", duplicate: false, phase: "active" } });
    callback({ event: "run.snapshot", data: { run_id: "run-1", status: "completed", tools: [], approval_id: null, child_run_id: null } });
    callback({ event: "run.completed", data: { run_id: "run-1", final_message: { content: "确认正文" } } });
    callback({ event: "message.delta", data: { run_id: "run-1", content: "晚到片段" } });
  });
  const { result } = renderHook(() => useAssistantWorkspace());
  await waitFor(() => expect(result.current.loading).toBe(false));
  await act(() => result.current.send("工作"));
  expect(result.current.messages.find((message) => message.role === "assistant")?.content).toBe("确认正文");
});

it("引用失权时释放未被接收的请求，允许用户更换引用后重发", async () => {
  api.submit.mockRejectedValueOnce(new ApiError("无权引用", "forbidden", 403));
  const { result } = renderHook(() => useAssistantWorkspace());
  await waitFor(() => expect(result.current.loading).toBe(false));
  await act(() => result.current.send("当时原文是什么", 31));
  expect(api.submit.mock.calls[0][0]).toMatchObject({ content: "当时原文是什么", reply_to_notification_id: 31 });
  expect(result.current.pending).toBeNull();
  expect(result.current.error).toBe("无权引用");
});
