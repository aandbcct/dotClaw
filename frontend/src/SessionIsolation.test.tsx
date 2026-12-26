import { act, fireEvent, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { App } from "./App";
import type { SessionSummary } from "./types";
import { useSessionWorkspace } from "./useSessionWorkspace";

const a: SessionSummary = { id: "a", title: "会话 A", agent_id: "default", model: "chat-model", created_at: "2026-10-22T00:00:00Z", updated_at: "2026-10-22T00:00:00Z" };
const b = { ...a, id: "b", title: "会话 B" };
const encoder = new TextEncoder();
const block = (name: string, data: Record<string, unknown>) => encoder.encode(`event: ${name}\ndata: ${JSON.stringify(data)}\n\n`);
const json = (data: unknown) => new Response(JSON.stringify(data), { headers: { "Content-Type": "application/json" } });
const emptyFollowups = { items: [], next_after_id: null, next_before_id: null };
const sse = (body: BodyInit) => new Response(body, { headers: { "Content-Type": "text/event-stream" } });
const snapshot = (sequence: number, status: string, committing = false) => encoder.encode(
  "id: e" + sequence + "-c0\nevent: run.snapshot\ndata: " + JSON.stringify({
    run_id: "r1", generation: "host", event_sequence: sequence, control_revision: 0, status, committing, tools: [],
  }) + "\n\n");
afterEach(() => { vi.unstubAllGlobals(); localStorage.clear(); });

it.each(["活动流", "消息流"])("%s先确认完成时，已保存的回答可朗读、复制和引用，旧快照不解锁下一条", async (first) => {
  const messages: ReadableStreamDefaultController<Uint8Array>[] = [];
  const observations: ReadableStreamDefaultController<Uint8Array>[] = [];
  const answer = "已保存的最终回答";
  let saved = false;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/sessions")) return json([a]);
    if (url.includes("/activity")) return json(null);
    if (url.endsWith("/messages")) return sse(new ReadableStream<Uint8Array>({ start(controller) { messages.push(controller); } }));
    if (url.endsWith("/events")) return sse(new ReadableStream<Uint8Array>({ start(controller) { observations.push(controller); } }));
    if (url.endsWith("/sessions/a")) return json({ ...a, messages: saved ? [
      { id: "q1", role: "user", content: "第一条", created_at: a.created_at },
      { id: "q1:assistant", role: "assistant", run_ids: ["r1"], content: answer, created_at: a.created_at },
    ] : [] });
    if (url.endsWith("/assistant/state")) return json({ current_episode: null, active_turn: null, focus: null, model_id: a.model, organizing: { pending: 0, failed: 0, failed_batch_ids: [], index_failed_turn_ids: [] } });
    return json({ ...emptyFollowups, unread_count: 0, watermark: 0, has_more: false });
  }));
  const user = userEvent.setup();
  const speak = vi.fn();
  vi.stubGlobal("speechSynthesis", { getVoices: () => [{ localService: true, lang: "zh-CN" }], speak, cancel: vi.fn() });
  vi.stubGlobal("SpeechSynthesisUtterance", class { text: string; constructor(text: string) { this.text = text; } });
  render(<App />);
  await screen.findByRole("button", { name: "当前会话更多操作" });
  const input = screen.getByRole("textbox", { name: "输入消息" }) as HTMLTextAreaElement;
  await user.type(input, "第一条");
  await user.click(screen.getByRole("button", { name: "发送消息" }));
  await act(async () => {
    messages[0].enqueue(block("run.accepted", { session_id: a.id, run_id: "r1" }));
    messages[0].enqueue(block("message.delta", { run_id: "r1", content: "首轮片段", kind: "response_delta" }));
  });
  await act(async () => { observations[0].enqueue(snapshot(1, "running", true)); });
  const actions = ["朗读", "复制回答", "引用到输入框"];
  for (const name of actions) expect(screen.queryByRole("button", { name })).toBeNull();

  saved = true;
  if (first === "活动流") {
    await act(async () => { observations[0].enqueue(snapshot(2, "completed")); });
    // 强制让历史回填替换本地消息 ID，随后原消息流才结束。
    await screen.findByText(answer);
  }
  await act(async () => {
    messages[0].enqueue(block("run.completed", { run_id: "r1", final_message: { content: answer } }));
    messages[0].close();
  });
  const completed = within((await screen.findByText(answer)).closest("article")!);
  if (first === "消息流") await act(async () => { observations[0].enqueue(snapshot(2, "completed")); });
  await user.click(completed.getByRole("button", { name: "朗读" }));
  expect(speak.mock.calls[0][0].text).toBe(answer);
  await user.click(completed.getByRole("button", { name: "停止朗读" }));
  await user.click(completed.getByRole("button", { name: "复制回答" }));
  expect(await navigator.clipboard.readText()).toBe(answer);
  await user.click(completed.getByRole("button", { name: "引用到输入框" }));
  expect(input.value).toBe(answer);

  await user.click(screen.getByRole("button", { name: "发送消息" }));
  await act(async () => {
    messages[1].enqueue(block("run.accepted", { session_id: a.id, run_id: "r2" }));
    messages[1].enqueue(block("message.delta", { run_id: "r2", content: "下一轮片段", kind: "response_delta" }));
  });
  await act(async () => { observations[0].enqueue(snapshot(3, "completed")); observations[0].close(); });
  const current = within((await screen.findByText("下一轮片段")).closest("article")!);
  for (const name of actions) {
    expect(current.queryByRole("button", { name })).toBeNull();
    expect(completed.getByRole("button", { name })).toBeTruthy();
  }
  await act(async () => { messages[1].enqueue(block("run.cancelled", { run_id: "r2" })); messages[1].close(); observations[1].close(); });
});

it.each(["跨轮成功", "跨轮失败", "同轮失败"])("活动流触发的历史回填迟到时只处理同轮结果：%s", async (outcome) => {
  const first = [
    { id: "q1", role: "user", content: "第一条", created_at: a.created_at },
    { id: "q1:assistant", role: "assistant", run_ids: ["r1"], content: "第一轮回答", created_at: a.created_at },
  ];
  const both = [...first,
    { id: "q2", role: "user", content: "第二条", created_at: a.created_at },
    { id: "q2:assistant", role: "assistant", run_ids: ["r2"], content: "第二轮回答", created_at: a.created_at },
  ];
  let stream!: ReadableStreamDefaultController<Uint8Array>;
  let release!: () => void;
  let reads = 0;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/activity")) return json(null);
    if (url.endsWith("/messages")) return sse(new ReadableStream<Uint8Array>({ start(controller) { stream = controller; } }));
    if (url.endsWith("/r1/events")) return sse(snapshot(2, "completed"));
    if (url.endsWith("/r2/events")) return sse("");
    if (!url.endsWith("/sessions/a")) throw new Error("意外请求：" + url);
    const read = ++reads;
    if (read === 1) return json({ ...a, messages: [] });
    if (read === 2) {
      // 挂起活动流的回填，让随后消息流的回填先完成并替换本地 ID。
      await new Promise<void>((resolve) => { release = resolve; });
      if (outcome !== "跨轮成功") throw new Error("首轮历史请求失败");
    }
    return read <= 3 ? json({ ...a, title: "第一轮", messages: first }) : json({ ...a, title: "第二轮", messages: both });
  }));
  const { result } = renderHook(() => useSessionWorkspace({ autoLoad: false }));
  await act(async () => { await result.current.open(a); });
  let sending!: Promise<void>;
  await act(async () => {
    sending = result.current.send(a.id, "第一条");
    stream.enqueue(block("run.accepted", { session_id: a.id, run_id: "r1" }));
  });
  expect(reads).toBe(2);
  await act(async () => {
    stream.enqueue(block("run.completed", { run_id: "r1" }));
    stream.close();
    await sending;
  });
  expect(result.current.view.activeMessageId).toBe("q1:assistant");
  if (outcome !== "同轮失败") {
    await act(async () => {
      const next = result.current.send(a.id, "第二条");
      stream.enqueue(block("run.accepted", { session_id: a.id, run_id: "r2" }));
      stream.enqueue(block("run.completed", { run_id: "r2" }));
      stream.close();
      await next;
    });
    expect(result.current.view.activeMessageId).toBe("q2:assistant");
  }
  await act(async () => { release(); });
  if (outcome === "同轮失败") {
    expect(result.current.view.statusError).toContain("完成记录读取失败，首轮历史请求失败");
    return;
  }
  expect(result.current.view.messages.map((message) => message.id)).toEqual(both.map((message) => message.id));
  expect(result.current.selected?.title).toBe("第二轮");
  expect(result.current.view).toMatchObject({ phase: "completed", runId: "r2", activeMessageId: "q2:assistant", statusError: "" });
  expect(result.current.view.messages.at(-1)).toMatchObject({ content: "第二轮回答", pending: false, execution: { stage: "completed", statusError: "" } });
});

it("两会话流、错误、停止和完成回填相互隔离，不抢走当前焦点", async () => {
  const controllers = new Map<string, ReadableStreamDefaultController<Uint8Array>>();
  const cancelled: string[] = [];
  let aDone = false;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.includes("/assistant/followup-messages")) return json(emptyFollowups);
    if (url.endsWith("/assistant/state")) return json({ current_episode: null, active_turn: null, focus: null, model_id: "chat-model", organizing: { pending: 0, failed: 0, failed_batch_ids: [], running_batch_id: null, index_failed_turn_ids: [], index_failed_count: 0, blocked_batch_id: null, blocked_reason: null } });
    if (url.endsWith("/sessions")) return json([a, b]);
    if (url.includes("/activity")) return json(null);
    if (url.endsWith("/messages")) {
      const id = url.includes("/a/") ? "a" : "b";
      return sse(new ReadableStream<Uint8Array>({ start(controller) { controllers.set(id, controller); } }));
    }
    if (url.endsWith("/cancel")) {
      cancelled.push(url);
      controllers.get("b")!.enqueue(block("run.cancelled", { run_id: "rb" }));
      controllers.get("b")!.close();
      return json({ run_id: "rb" });
    }
    if (url.endsWith("/a")) return json({ ...a, messages: aDone ? [{ id: "saved-a", run_ids: ["ra"], role: "assistant", content: "A 最终回答", created_at: a.updated_at }] : [] });
    return json({ ...b, messages: [] });
  }));
  const user = userEvent.setup(); render(<App />);
  await screen.findByRole("button", { name: "当前会话更多操作" });
  await user.type(screen.getByRole("textbox", { name: "输入消息" }), "A 问题");
  await user.click(screen.getByRole("button", { name: "发送消息" }));
  expect(await screen.findByText("正在发送", { exact: true })).toBeTruthy();
  await act(async () => { controllers.get("a")!.enqueue(block("run.accepted", { session_id: "a", run_id: "ra" })); });
  expect(await screen.findByText("处理中", { exact: true })).toBeTruthy();
  await act(async () => { controllers.get("a")!.enqueue(block("message.delta", { run_id: "ra", content: "A 部分", kind: "response_delta" })); });
  await screen.findByText("A 部分");
  await user.click(screen.getByRole("button", { name: "会话 B" }));
  await user.type(screen.getByRole("textbox", { name: "输入消息" }), "B 草稿");
  await act(async () => { controllers.get("a")!.enqueue(block("message.delta", { run_id: "ra", content: "继续", kind: "response_delta" })); });
  expect(screen.queryByText("A 部分继续")).toBeNull();
  expect((screen.getByRole("textbox", { name: "输入消息" }) as HTMLTextAreaElement).value).toBe("B 草稿");
  await user.click(screen.getByRole("button", { name: "发送消息" }));
  await act(async () => { controllers.get("b")!.enqueue(block("run.accepted", { session_id: "b", run_id: "rb" })); });
  expect(await screen.findByText("处理中", { exact: true })).toBeTruthy();
  expect(screen.queryByText("运行 ID：ra")).toBeNull();
  expect(screen.getByText("运行 ID：rb")).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "停止运行" }));
  await waitFor(() => expect(cancelled).toEqual(["/api/v1/sessions/b/cancel"]));
  expect(screen.getByRole("button", { name: "会话 B" }).getAttribute("aria-current")).toBe("page");
  aDone = true;
  await act(async () => {
    controllers.get("a")!.enqueue(block("run.completed", { run_id: "ra", final_message: { content: "A 最终回答" } }));
    controllers.get("a")!.close();
  });
  expect(screen.queryByText("A 最终回答")).toBeNull();
  await user.click(screen.getByRole("button", { name: "会话 A" }));
  expect(await screen.findByText("A 最终回答")).toBeTruthy();
  expect(screen.queryByText("B 草稿")).toBeNull();
});

it("上翻阅读不跟随流更新，回到底部后继续跟随", async () => {
  let controller: ReadableStreamDefaultController<Uint8Array> | undefined;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/notifications/capabilities")) return json({ system_channel: "browser", native_enabled: false, native_error: null });
    if (url.includes("/assistant/followup-messages")) return json(emptyFollowups);
    if (url.endsWith("/assistant/state")) return json({ current_episode: null, active_turn: null, focus: null, model_id: "chat-model", organizing: { pending: 0, failed: 0, failed_batch_ids: [], running_batch_id: null, index_failed_turn_ids: [], index_failed_count: 0, blocked_batch_id: null, blocked_reason: null } });
    if (url.endsWith("/sessions")) return json([a]);
    if (url.includes("/activity")) return json(null);
    if (url.endsWith("/messages")) return sse(new ReadableStream<Uint8Array>({ start(value) { controller = value; } }));
    return json({ ...a, messages: [] });
  }));
  const user = userEvent.setup(); render(<App />);
  await screen.findByRole("button", { name: "当前会话更多操作" });
  await user.type(screen.getByRole("textbox", { name: "输入消息" }), "长回答"); await user.click(screen.getByRole("button", { name: "发送消息" }));
  const region = screen.getByRole("region", { name: "对话内容" });
  Object.defineProperties(region, { scrollHeight: { configurable: true, value: 1200 }, clientHeight: { configurable: true, value: 400 }, scrollTop: { configurable: true, writable: true, value: 100 } });
  fireEvent.scroll(region);
  await act(async () => { controller!.enqueue(block("message.delta", { content: "新增内容", kind: "response_delta" })); });
  expect(region.scrollTop).toBe(100);
  await user.click(screen.getByRole("button", { name: /有新内容 · 回到底部/ }));
  expect(region.scrollTop).toBe(1200);
  await act(async () => { controller!.enqueue(block("run.cancelled", {})); controller!.close(); });
});

it("刷新后只轮询已知运行并回填最终结果，不重复发送", async () => {
  let done = false;
  const mock = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/assistant/followup-messages")) return json(emptyFollowups);
    if (url.endsWith("/assistant/state")) return json({ current_episode: null, active_turn: null, focus: null, model_id: "chat-model", organizing: { pending: 0, failed: 0, failed_batch_ids: [], running_batch_id: null, index_failed_turn_ids: [], index_failed_count: 0, blocked_batch_id: null, blocked_reason: null } });
    if (url.endsWith("/sessions")) return json([a]);
    if (url.includes("/activity")) return json({ run_id: "ra", status: done ? "completed" : "running", tools: [], approval_id: null, child_run_id: null });
    return json({ ...a, messages: done ? [{ id: "saved", role: "assistant", content: "后台最终结果", created_at: a.updated_at }] : [] });
  });
  vi.stubGlobal("fetch", mock); render(<App />);
  await screen.findByText("结果待确认", { exact: true });
  done = true;
  await screen.findByText("后台最终结果", {}, { timeout: 2500 });
  expect(mock.mock.calls.some(([input]) => String(input).endsWith("/messages"))).toBe(false);
});

it("待审批入口显式展示，展开参数后才能决定并继续消费恢复流", async () => {
  let resolved = false;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/assistant/followup-messages")) return json(emptyFollowups);
    if (url.endsWith("/assistant/state")) return json({ current_episode: null, active_turn: null, focus: null, model_id: "chat-model", organizing: { pending: 0, failed: 0, failed_batch_ids: [], running_batch_id: null, index_failed_turn_ids: [], index_failed_count: 0, blocked_batch_id: null, blocked_reason: null } });
    if (url.endsWith("/sessions")) return json([a]);
    if (url.includes("/activity")) return json({ run_id: "ra", status: resolved ? "cancelled" : "waiting_approval", approval_id: "approve-a", approval_call_id: "c", child_run_id: null, tools: [{ call_id: "c", name: "write", status: "approval_required", arguments: { path: "demo.txt" }, result: "", error: "", started_at: "", completed_at: "" }] });
    if (url.includes("/approvals/")) { resolved = true; return sse(block("run.cancelled", { run_id: "ra" })); }
    return json({ ...a, messages: [] });
  }));
  const user = userEvent.setup(); render(<App />);
  await screen.findByRole("group", { name: "工具审批" });
  await user.click(screen.getByText("参数", { selector: "summary" }));
  expect(screen.getAllByText(/demo.txt/).length).toBeGreaterThan(0);
  await user.click(screen.getByRole("button", { name: "批准并继续" }));
  await waitFor(() => expect(screen.queryByRole("button", { name: "批准并继续" })).toBeNull());
  expect(resolved).toBe(true);
});

it("恢复检查点调用原运行接口，失败消息只显示在所属会话", async () => {
  let restored = false;
  const calls: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input); calls.push(url);
    if (url.includes("/assistant/followup-messages")) return json(emptyFollowups);
    if (url.endsWith("/assistant/state")) return json({ current_episode: null, active_turn: null, focus: null, model_id: "chat-model", organizing: { pending: 0, failed: 0, failed_batch_ids: [], running_batch_id: null, index_failed_turn_ids: [], index_failed_count: 0, blocked_batch_id: null, blocked_reason: null } });
    if (url.endsWith("/sessions")) return json([a, b]);
    if (url.includes("/b/activity")) return json(null);
    if (url.includes("/activity")) return json({ run_id: "ra", status: restored ? "failed" : "recoverable", tools: [], approval_id: null, child_run_id: null });
    if (url.endsWith("/runs/ra/resume")) {
      restored = true;
      return sse(block("run.failed", { run_id: "ra", error: { message: "A 恢复失败" } }));
    }
    return json({ ...(url.endsWith("/b") ? b : a), messages: [] });
  }));
  const user = userEvent.setup(); render(<App />);
  await screen.findByRole("button", { name: "恢复运行" });
  await user.click(screen.getByRole("button", { name: "恢复运行" }));
  await screen.findByText("A 恢复失败");
  await user.keyboard("{Escape}");
  await user.click(screen.getByRole("button", { name: "会话 B" }));
  expect(screen.queryByText("A 恢复失败")).toBeNull();
  await user.type(screen.getByRole("textbox", { name: "输入消息" }), "B 保留草稿");
  await user.click(screen.getByRole("button", { name: "会话 A" }));
  expect(await screen.findByText("A 恢复失败")).toBeTruthy();
  expect(calls.some((url) => url.endsWith("/messages"))).toBe(false);
});

it("终态历史尚未回填时保留下一条草稿，不静默吞掉提交", async () => {
  let reads = 0, sends = 0;
  let finishHistory: (response: Response) => void = () => undefined;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/notifications/capabilities")) return json({ system_channel: "browser", native_enabled: false, native_error: null });
    if (url.includes("/assistant/followup-messages")) return json(emptyFollowups);
    if (url.endsWith("/assistant/state")) return json({ current_episode: null, active_turn: null, focus: null, model_id: "chat-model", organizing: { pending: 0, failed: 0, failed_batch_ids: [], running_batch_id: null, index_failed_turn_ids: [], index_failed_count: 0, blocked_batch_id: null, blocked_reason: null } });
    if (url.startsWith("/api/v1/notifications?")) return json({ items: [], next_before_id: null, unread_count: 0, watermark: 0 });
    if (url.startsWith("/api/v1/notifications/changes?")) return json({ items: [], next_after_id: 0, has_more: false, unread_count: 0, watermark: 0 });
    if (url.endsWith("/sessions")) return json([a]);
    if (url.includes("/activity")) return json(null);
    if (url.endsWith("/messages")) {
      sends++;
      return sse(block(sends === 1 ? "run.completed" : "run.cancelled", { run_id: "r" + sends, final_message: { content: "首轮完成" } }));
    }
    if (++reads === 2) return new Promise<Response>((resolve) => { finishHistory = resolve; });
    return json({ ...a, messages: [] });
  }));
  const user = userEvent.setup(); render(<App />);
  await screen.findByRole("button", { name: "当前会话更多操作" });
  await user.type(screen.getByRole("textbox", { name: "输入消息" }), "第一条");
  await user.click(screen.getByRole("button", { name: "发送消息" }));
  await screen.findByText("首轮完成");
  await user.type(screen.getByRole("textbox", { name: "输入消息" }), "第二条保留");
  fireEvent.keyDown(screen.getByRole("textbox", { name: "输入消息" }), { key: "Enter" });
  expect(sends).toBe(1);
  expect((screen.getByRole("textbox", { name: "输入消息" }) as HTMLTextAreaElement).value).toBe("第二条保留");
  await act(async () => { finishHistory(json({ ...a, messages: [] })); });
  await user.click(await screen.findByRole("button", { name: "发送消息" }));
  await waitFor(() => expect(sends).toBe(2));
});
