import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { useAssistantWorkspace } from "./useAssistantWorkspace";
import { ApiError } from "./api";
import type { AssistantMessageRequest, AssistantState, AssistantTurn, StreamEvent, RunActivity } from "./types";

const api = vi.hoisted(() => ({ state: vi.fn(), turns: vi.fn(), submit: vi.fn(), watch: vi.fn(), activity: vi.fn() }));
vi.mock("./api", async (original) => ({ ...(await original<typeof import("./api")>()), getAssistantState: api.state, getAssistantTurns: api.turns, submitAssistantMessage: api.submit, watchRunActivity: api.watch, getAssistantRunActivity: api.activity }));
const episode = (id: string) => ({ id, title: id, title_kind: "fallback" as const, started_at: "2030-01-01T00:00:00Z", last_finished_at: null, closed_at: null, revision: 1, turn_count: 1 });
const state = (id: string | null): AssistantState => ({ current_episode: id ? episode(id) : null, active_turn: null, focus: null, model_id: "chat", organizing: { pending: 0, failed: 0, failed_batch_ids: [], running_batch_id: null, index_failed_turn_ids: [], index_failed_count: 0, blocked_batch_id: null, blocked_reason: null } });
const turn = (id: string, episodeId: string): AssistantTurn => ({ id, seq: 1, episode_id: episodeId, user_message_id: `u-${id}`, user_text: id, assistant_text: "已保存原文", accepted_at: "2030-01-01T00:00:00Z", finished_at: "2030-01-01T00:00:01Z", run_id: `r-${id}`, phase: "ended", outcome: "completed", error_code: null, error_message: null, fragment_state: "ready", reply_to_notification: null, work_refs: [] });
beforeEach(() => {
  sessionStorage.clear(); api.state.mockResolvedValue(state(null)); api.turns.mockResolvedValue({ items: [], next_cursor: null });
  api.watch.mockImplementation((_session, _run, _callback, signal: AbortSignal) => new Promise<void>((resolve) => signal.addEventListener("abort", () => resolve(), { once: true })));
  api.activity.mockResolvedValue({ run_id: "run-1", status: "running", tools: [], approval_id: null, child_run_id: null });
});
afterEach(() => { vi.clearAllMocks(); sessionStorage.clear(); });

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
});
