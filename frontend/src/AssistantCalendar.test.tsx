import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { AssistantWorkspace } from "./AssistantWorkspace";
import { AssistantResults } from "./AssistantResults";
import { AssistantBatchPreview } from "./AssistantBatchPreview";
import type { AssistantRunResults, CalendarReview, DisplayMessage } from "./types";

const mockWorkspace = vi.hoisted(() => vi.fn());
vi.mock("./useAssistantWorkspace", () => ({ useAssistantWorkspace: mockWorkspace }));

const review: CalendarReview = {
  origin: "tool", run_id: "r2", request_id: "request-2", version: 2, display_digest: "v2-digest", summary: "重新规划复习",
  changes: [{ task_id: "A", title: "高优先级复习", before: { start: "2026-12-29T18:00:00+08:00", end: "2026-12-29T19:00:00+08:00" },
    after: { start: "2026-12-29T20:00:00+08:00", end: "2026-12-29T21:00:00+08:00" }, reason: "锁定 B，保留 B 原位" }],
  risks: ["未排入 C，缺少连续两小时", "未自动移动关联准备项"], conflicts: [], alternatives: [], decisions: ["accept_change", "abandon"],
};
const results: AssistantRunResults = {
  schema_version: 1, run_id: "r2", result_sets: [],
  operations: [{ origin: "tool", operation_key: "old", assistant_id: "personal", run_id: "r2", call_id: "c1", tool_name: "tasks.update", arguments_hash: "", request_id: review.request_id, created_at: "",
    result: { schema_version: 1, operation: "tasks.update", outcome: "succeeded", data: null, task_refs: [], reminder_refs: [], changes: [], request_id: review.request_id, result_set_id: null, error: null, items: [],
      calendar_review: { ...review, version: 1, summary: "过期提案", display_digest: "old-digest" } } }],
};
const json = (data: unknown, status = 200) => new Response(JSON.stringify(data), { status });
const messages: DisplayMessage[] = [
  { id: "first", role: "assistant", run_ids: ["r1"], content: "第一次回答", created_at: "" },
  { id: "second", role: "assistant", run_ids: ["r2"], content: "第二次回答", created_at: "" },
  { id: "background", role: "assistant", run_ids: ["r3"], content: "后台运行", created_at: "", background_execution_id: "bg1" },
];
const props = { theme: "light" as const, onToggleTheme: vi.fn(), onOpenNavigation: vi.fn(), onFocusTask: vi.fn(), onOpenWork: vi.fn(), onOperationsCommitted: vi.fn() };
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

it("G11/G12/G20/G25/G26/G31 断流后按运行恢复有效方案，隐藏入口、旁栏、后台和过期版本不提交展示", async () => {
  mockWorkspace.mockReturnValue({
    messages, phase: "idle", state: null, pending: null, activities: {}, loading: false, streaming: false, busy: false,
    detached: false, error: "", activeMessageId: null, abandoningRunId: null, activity: null,
  });
  const writes: unknown[] = [];
  let denied = false;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (url.includes("/assistant/results?")) {
      const id = new URL(url, "http://localhost").searchParams.get("run_id");
      return json(id === "r2" ? results : { ...results, run_id: id, operations: [] });
    }
    if (url.includes("/calendar/reviews?origin=tool")) return denied ? json({ error: { code: "denied", message: "已失权" } }, 403) : json({ items: [
      review, { ...review, run_id: "r3", summary: "后台待决" }, { ...review, origin: "web", summary: "网页待决" },
      { ...review, run_id: "not-here", summary: "其他回复" },
    ] });
    if (url.endsWith("/calendar/reviews/request-2/presented")) {
      writes.push(JSON.parse(String(init?.body))); return json({ presented: true });
    }
    if (url.includes("followup")) return json({ items: [], next_before_id: null, next_after_id: null });
    throw new Error("意外请求 " + url);
  }));
  const { rerender } = render(<AssistantWorkspace {...props} active={false} />);
  await act(async () => { await Promise.resolve(); });
  expect(writes).toHaveLength(0);
  rerender(<AssistantWorkspace {...props} active />);
  expect(await screen.findByText(/请在助理对话中说明/)).toBeTruthy();
  const reply = within(screen.getByText("第二次回答").closest("article")!);
  expect(reply.getByText(/重新规划复习 · v2/)).toBeTruthy();
  expect(reply.getByText(/锁定 B/)).toBeTruthy();
  expect(reply.getByText(/未排入 C/)).toBeTruthy();
  expect(reply.getByText(/未自动移动关联准备项/)).toBeTruthy();
  expect(reply.getByText(/原安排 · .*18:00/)).toBeTruthy();
  expect(reply.getByText(/新安排 · .*20:00/)).toBeTruthy();
  expect(screen.queryByText(/后台待决|网页待决|其他回复|过期提案/)).toBeNull();
  expect(screen.queryByText("接受这版变更")).toBeNull();
  expect(writes).toEqual([{ version: review.version, display_digest: review.display_digest, operation_id: expect.any(String) }]);
  denied = true;
  fireEvent(window, new Event("focus"));
  await waitFor(() => expect(screen.queryByText(/重新规划复习 · v2/)).toBeNull());
  expect(await screen.findByText(/已失权/)).toBeTruthy();
});

it("G20/G26 助理结果侧栏只展示快照，不登记展示或提供决策", async () => {
  const fetchMock = vi.fn(); vi.stubGlobal("fetch", fetchMock);
  render(<AssistantResults results={[results]} loading={false} errors={[]} onOpenTask={vi.fn()} onRetry={vi.fn()} />);
  expect(screen.getByText(/过期提案 · v1/)).toBeTruthy();
  expect(screen.getByText(/当时的提案快照/)).toBeTruthy();
  expect(screen.queryByText("接受这版变更")).toBeNull();
  await act(async () => { await Promise.resolve(); });
  expect(fetchMock).not.toHaveBeenCalled();
});
it("G02/G13/G20/G24 助理按工具入口重读回执并显示整组差异，拒绝混入的 Web 回执", async () => {
  const op = results.operations[0];
  const receipt = { receipt_id: "rcpt/1", summary: "已交换两项", can_undo: true, changes: [
    { ...review.changes[0], before_version: 5, after_version: 6 }, { title: "待办 B", task_id: "B", before: review.changes[0].after, after: review.changes[0].before },
  ] };
  const fetchMock = vi.fn(async () => json(receipt));
  vi.stubGlobal("fetch", fetchMock);
  const run = { ...results, operations: [
    { ...op, result: { ...op.result, operation: "batch.apply" as const, calendar_review: null, receipt_id: "rcpt/1", impacts: ["准备项不动"] } },
    { ...op, origin: "web" as const, run_id: null, operation_key: "web-op", result: { ...op.result, receipt_id: "wrong" } },
  ] };
  const onOpen = vi.fn();
  render(<AssistantResults results={[run]} loading={false} errors={[]} onOpenTask={onOpen} onRetry={vi.fn()} />);
  expect(await screen.findByText(/已交换两项/)).toBeTruthy();
  expect(screen.getByText(/准备项不动/)).toBeTruthy();
  expect(screen.getByText("事务版本 · v5 → v6")).toBeTruthy();
  expect(screen.getAllByText(/新安排 ·/)).toHaveLength(2);
  expect(screen.getByText(/请在助理对话中说明/)).toBeTruthy();
  expect(screen.queryByText(/确认撤销这次安排/)).toBeNull();
  expect(fetchMock).toHaveBeenCalledExactlyOnceWith("/api/v1/calendar/receipts/rcpt%2F1?origin=tool", undefined);
  fireEvent.click(screen.getByText("待办 B"));
  expect(onOpen).toHaveBeenCalledExactlyOnceWith("B");
});
it("G02 空闲建议只在原前台回复展示时登记，侧栏只读，不登记待决或发起决定", async () => {
  mockWorkspace.mockReturnValue({
    messages, phase: "idle", state: null, pending: null, activities: {}, loading: false, streaming: false, busy: false,
    detached: false, error: "", activeMessageId: null, abandoningRunId: null, activity: null,
  });
  const slot = { start: "2026-12-29T08:00:00Z", end: "2026-12-29T09:30:00Z" };
  const suggestion: CalendarReview = {
    ...review, request_id: "slots-query1", version: 1, display_digest: "slots-digest",
    summary: "健身 90 分钟 · 可选时段", decisions: [], changes: [], risks: [], alternatives: [slot],
  };
  const original = results.operations[0];
  const result = {
    ...original.result, operation: "calendar.freebusy", calendar_review: null, calendar_suggestion: suggestion, request_id: null,
    data: { kind: "calendar_slots", timezone: "Asia/Shanghai", coverage: [{ source: "local", status: "complete", from: slot.start, until: slot.end, as_of: "2026-12-28T08:00:00Z" }],
      candidates: [{ ...slot, reasons: ["满足时长"] }], uncertain: [], busy: [], free: [slot], reasons: [] },
  };
  const posts: unknown[] = [];
  let release!: (response: Response) => void;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (url.includes("/assistant/results?")) {
      const id = new URL(url, "http://localhost").searchParams.get("run_id");
      if (id !== "r2") return json({ ...results, run_id: id, operations: [] });
      return new Promise<Response>((resolve) => { release = resolve; });
    }
    if (url.includes("/calendar/reviews?origin=tool")) return json({ items: [] });
    if (url.includes("followup")) return json({ items: [], next_before_id: null, next_after_id: null });
    posts.push({ url, body: JSON.parse(String(init?.body)) });
    return json({ presented: true });
  }));
  const onOperationsCommitted = vi.fn();
  render(<AssistantWorkspace {...props} active onOperationsCommitted={onOperationsCommitted} />);
  fireEvent.click(screen.getByRole("button", { name: "事务结果" }));
  await act(async () => release(json({ ...results, operations: [
    { ...original, result },
    { ...original, operation_key: "different-run", result: { ...result, calendar_suggestion: { ...suggestion, run_id: "r3", summary: "其他运行" } } },
    { ...original, origin: "web", operation_key: "wrong-origin", result: { ...result, calendar_suggestion: { ...suggestion, summary: "网页候选" } } },
  ] })));
  expect(screen.getAllByText("满足时长").length).toBeGreaterThan(0);
  expect(screen.queryByLabelText("空闲时段建议")).toBeNull();
  expect(posts).toHaveLength(0);
  fireEvent.click(screen.getByRole("button", { name: "关闭" }));
  const reply = within(screen.getByText("第二次回答").closest("article")!);
  expect(await reply.findByText(/请在助理对话中说明要安排的时段/)).toBeTruthy();
  expect(reply.getByText(/健身 90 分钟/)).toBeTruthy();
  expect(reply.getByText(/仅本地日程，外部未核对/)).toBeTruthy();
  expect(reply.getByText(/满足时长/)).toBeTruthy();
  expect(reply.getByText(/备选 1 · .*16:00.*17:30/)).toBeTruthy();
  expect(screen.queryByLabelText("日程待确认")).toBeNull();
  expect(screen.queryByText(/网页候选|其他运行|放弃本次请求/)).toBeNull();
  expect(posts).toEqual([{ url: "/api/v1/calendar/reviews/slots-query1/presented",
    body: { version: 1, display_digest: "slots-digest", operation_id: expect.any(String) } }]);
  expect(onOperationsCommitted).not.toHaveBeenCalled();
});
it("G13/G27 批量审批可核对完整前后时段、估时与忙闲，预览本身不登记展示", () => {
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  const before = { kind: "task" as const, event_time: null, scheduled_time: { kind: "datetime" as const, value: "2026-12-29T10:00:00+08:00" },
    end_time: { kind: "datetime" as const, value: "2026-12-29T11:00:00+08:00" }, estimated: true, busy: true, time_text: "第一场", related_task_id: null };
  const after = { ...before, scheduled_time: before.end_time, end_time: { ...before.end_time, value: "2026-12-29T12:00:00+08:00" }, estimated: false, busy: false };
  const target = { id: "t", title: "准备", description: "", version: 2, status: "pending" as const, deadline: null, planning: before };
  render(<AssistantBatchPreview onRetry={vi.fn()} state={{ status: "loaded", error: "", preview: {
    request_id: "batch", version: 4, hash: "hash", items: [{ target, before: { planning: before }, after: { planning: after }, command: {} }],
  } }} />);
  expect(screen.getByText(/已核对提案 v4/)).toBeTruthy();
  expect(screen.getByText(/10:00.*11:00.*估时/).tagName).toBe("DEL");
  expect(screen.getByText(/11:00.*12:00.*不占用/).tagName).toBe("INS");
  expect(fetchMock).not.toHaveBeenCalled();
});
