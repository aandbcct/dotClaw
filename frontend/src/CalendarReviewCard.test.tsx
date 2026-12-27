import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { CalendarReviewCard } from "./CalendarReviewCard";
import { CalendarHistory } from "./CalendarHistory";
import { PersonalTasks } from "./PersonalTasks";
import type { CalendarReview } from "./types";

const timezone = "Asia/Shanghai";
const period = { start: "2026-12-29T15:00:00+08:00", end: "2026-12-29T16:00:00+08:00" };
const alternative = { start: "2026-12-29T15:30:00+08:00", end: "2026-12-29T16:30:00+08:00" };
const review: CalendarReview = {
  request_id: "review-1", version: 3, display_digest: "digest-3", origin: "web", summary: "模拟面试与组会冲突",
  changes: [{ title: "模拟面试", before: null, after: period, reason: "提前半小时提醒" }],
  conflicts: [{ task_id: "existing", title: "组会", start: period.start, end: alternative.start }],
  risks: ["准备时间不足"], impacts: ["跟进节点将在结束后检查"], alternatives: [alternative], decisions: ["accept_overlap", "abandon"],
};
const ok = { outcome: "succeeded", changes: [], task_refs: [] };
const json = (data: unknown, status = 200) => new Response(JSON.stringify(data), { status });
const conflict = (details: CalendarReview, code = "calendar_conflict") => json({ error: { code, message: "请重新核对", details } }, 409);
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

it("G08/G09/G14 原创建返回 409 后完整展示，改选沿用草稿和初始提醒，带待决引用及新操作键", async () => {
  const requests: Array<{ url: string; body: Record<string, unknown> }> = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init: RequestInit = {}) => {
    if (init.body) requests.push({ url, body: JSON.parse(String(init.body)) });
    if (url.endsWith("/settings")) return json({ general: { scheduler_enabled: true } });
    if (url.includes("/personal-tasks?")) return json({ items: [], total: 0, has_more: false, timezone });
    if (url.endsWith("/personal-tasks")) return requests.length === 1 ? conflict(review) : json({ id: "created" });
    if (url.endsWith("/presented")) return json({ presented: true });
    throw new Error("未预期请求 " + url);
  }));
  render(<PersonalTasks onOpenNavigation={vi.fn()} />);
  fireEvent.click(screen.getByText("列表"));
  await waitFor(() => expect((screen.getByText("新建") as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(screen.getByText("新建"));
  for (const [label, value] of [["标题", "模拟面试"], ["事务种类", "event"], ["安排类型", "datetime"], ["事件日期", "2026-12-29"],
    ["事件时刻", "15:00"], ["结束方式", "duration"], ["时长（分钟）", "60"], ["添加提醒", "before_start"]]) {
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
  }
  fireEvent.click(screen.getByText("保存事务"));
  expect(await screen.findByText(/与「组会」重叠 · .*15:00.*15:30/)).toBeTruthy();
  expect(screen.getByText(/准备时间不足/)).toBeTruthy();
  expect(screen.getByText(/提前半小时提醒/)).toBeTruthy();
  expect(screen.getByText("联动 · 跟进节点将在结束后检查")).toBeTruthy();
  fireEvent.click(await screen.findByText("改选此时段"));
  expect((screen.getByLabelText("事件时刻") as HTMLInputElement).value).toBe("15:30");
  fireEvent.click(screen.getByText("保存事务"));
  expect(await screen.findByText("事务及提醒已创建")).toBeTruthy();
  expect(requests.map((item) => item.url)).toEqual(["/api/v1/personal-tasks", "/api/v1/calendar/reviews/review-1/presented", "/api/v1/personal-tasks"]);
  expect(requests[1].body).toEqual({ operation_id: expect.any(String), version: 3, display_digest: "digest-3" });
  expect(requests[2].body).toMatchObject({ title: "模拟面试", review_id: "review-1", review_version: 3, planning: {
    event_time: { value: alternative.start }, end_time: { value: alternative.end },
  }, reminders: [{ kind: "before_event", offset_minutes: 30 }] });
  expect(new Set(requests.map((item) => item.body.operation_id)).size).toBe(3);
});

it("G10/G23/G33 展示登记前禁用确认，冲突升版必须重显，断流只重试同键且不重传冲突依据", async () => {
  const presented: unknown[] = [], actions: Record<string, unknown>[] = [];
  let release!: (data: Response) => void;
  const next = { ...review, version: 4, display_digest: "digest-4", summary: "新增第三项重叠" };
  vi.stubGlobal("fetch", vi.fn(async (url: string, init: RequestInit) => {
    const body = JSON.parse(String(init.body));
    if (url.endsWith("/presented")) {
      presented.push(body);
      if (presented.length === 1) return new Promise<Response>((resolve) => { release = resolve; });
      return json({ presented: true });
    }
    if (url.endsWith("/resolve")) {
      actions.push(body);
      if (actions.length === 1) return conflict(next, "review_changed");
      if (actions.length === 2) throw new Error("响应中断");
      return json(ok);
    }
    throw new Error("意外请求 " + url);
  }));
  const resolved = vi.fn();
  render(<CalendarReviewCard origin="web" review={review} onResolved={resolved} />);
  const confirm = screen.getByText("保留所列重叠及风险") as HTMLButtonElement;
  expect(confirm.disabled).toBe(true);
  await waitFor(() => expect(presented).toHaveLength(1));
  await act(async () => release(json({ presented: true })));
  fireEvent.click(confirm);
  expect(await screen.findByText("新增第三项重叠 · v4")).toBeTruthy();
  await waitFor(() => expect(presented).toHaveLength(2));
  expect(resolved).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText("保留所列重叠及风险"));
  fireEvent.click(await screen.findByText("按原请求重试"));
  await waitFor(() => expect(resolved).toHaveBeenCalledExactlyOnceWith(ok, "accept_overlap"));
  expect(actions[1]).toEqual({ request_id: review.request_id, expected_version: 4, decision: "accept_overlap", display_digest: "digest-4", operation_id: expect.any(String) });
  expect(actions[0].operation_id).not.toBe(actions[1].operation_id);
  expect(actions[2]).toEqual(actions[1]);
});

it("G20/G26 隐藏页、错入口和错误运行不登记，恢复后只能在原助理对话决定", async () => {
  const fetchMock = vi.fn(async () => json({ presented: true }));
  vi.stubGlobal("fetch", fetchMock);
  const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(true);
  const tool = { ...review, origin: "tool" as const, run_id: "r1" };
  const { rerender } = render(<CalendarReviewCard origin="web" review={tool} onResolved={vi.fn()} />);
  expect(screen.queryByText(/模拟面试/)).toBeNull();
  rerender(<CalendarReviewCard origin="tool" runId="r2" review={tool} />);
  expect(screen.queryByText(/模拟面试/)).toBeNull();
  rerender(<CalendarReviewCard origin="tool" runId="r1" review={tool} />);
  await act(async () => { await Promise.resolve(); });
  expect(fetchMock).not.toHaveBeenCalled();
  hidden.mockReturnValue(false);
  fireEvent(document, new Event("visibilitychange"));
  expect(await screen.findByText(/请在助理对话中说明/)).toBeTruthy();
  expect(screen.queryAllByRole("button")).toHaveLength(0);
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it("G17/G28/G29 重新打开网页只列本入口摘要，点击后重读最新版本，明确放弃才调用 resolve", async () => {
  const calls: string[] = [];
  const onResolved = vi.fn();
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    calls.push(url);
    if (url.endsWith("/reviews?origin=web")) return json({ items: [review, { ...review, origin: "tool", summary: "助理专属" }] });
    if (url.endsWith("/reviews/review-1")) return json({ ...review, version: 5, display_digest: "latest" });
    if (url.endsWith("/presented")) return json({ presented: true });
    if (url.endsWith("/resolve")) {
      expect(JSON.parse(String(init?.body))).toEqual({ decision: "abandon", expected_version: 5, display_digest: "latest", request_id: "review-1", operation_id: expect.any(String) });
      return json(ok);
    }
    throw new Error(url);
  }));
  render(<CalendarHistory timezone={timezone} revision={1} onOpen={vi.fn()} onResolved={onResolved} />);
  const open = await screen.findByText("待确认 · " + review.summary);
  expect(screen.queryByText(/助理专属/)).toBeNull();
  expect(calls).toEqual(["/api/v1/calendar/reviews?origin=web"]);
  fireEvent.click(open);
  expect(await screen.findByText(review.summary + " · v5")).toBeTruthy();
  const abandon = screen.getByText("放弃本次请求") as HTMLButtonElement;
  await waitFor(() => expect(abandon.disabled).toBe(false));
  fireEvent.click(abandon);
  await waitFor(() => expect(onResolved).toHaveBeenCalledExactlyOnceWith(ok, "abandon"));
});

it("G19/G24/G33 撤销只提交回执 ID 和操作键，冲突时不分项写回或宣称成功", async () => {
  const receipt = { receipt_id: "rcpt/2", summary: "已排两项", changes: [...review.changes, { title: "复习", after: alternative }], can_undo: true };
  const writes: unknown[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith("/reviews?origin=web")) return json({ items: [] });
    if (url.endsWith("/receipts")) return json({ items: [receipt] });
    if (url.endsWith("/receipts/rcpt%2F2")) return json(receipt);
    if (url.endsWith("/receipts/rcpt%2F2/undo")) {
      writes.push(JSON.parse(String(init?.body)));
      return json({ error: { code: "version_conflict", message: "提醒已修改，撤销中止" } }, 409);
    }
    throw new Error(url);
  }));
  const onResolved = vi.fn();
  render(<CalendarHistory timezone={timezone} revision={1} onOpen={vi.fn()} onResolved={onResolved} />);
  fireEvent.click(screen.getByText("日程回执与撤销"));
  fireEvent.click(await screen.findByText(/查看撤销范围/));
  expect(await screen.findByText("复习")).toBeTruthy();
  expect(screen.getByText("模拟面试")).toBeTruthy();
  fireEvent.click(screen.getByText("确认撤销这次安排"));
  expect(await screen.findByText("提醒已修改，撤销中止")).toBeTruthy();
  expect(writes).toEqual([{ operation_id: expect.any(String) }]);
  expect(onResolved).not.toHaveBeenCalled();
});
it("G02/G19/G24 网页写成功后显示实际影响，使用写回执 ID 刷新撤销资格", async () => {
  const calls: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    calls.push(url);
    if (url.endsWith("/settings")) return json({ general: { scheduler_enabled: true } });
    if (url.endsWith("/reviews?origin=web")) return json({ items: [] });
    if (url.includes("/personal-tasks?")) return json({ items: [], total: 0, has_more: false, timezone });
    if (url.endsWith("/personal-tasks") && init?.method === "POST") return json({ id: "t1", impacts: ["材料未自动改期"], receipt_id: "web/rcpt" });
    if (url.endsWith("/calendar/receipts/web%2Frcpt")) return json({ receipt_id: "web/rcpt", summary: "面试已保存", changes: review.changes, can_undo: false });
    throw new Error(url);
  }));
  render(<PersonalTasks onOpenNavigation={vi.fn()} />);
  fireEvent.click(screen.getByText("列表"));
  await waitFor(() => expect((screen.getByText("新建") as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(screen.getByText("新建"));
  fireEvent.change(screen.getByLabelText("标题"), { target: { value: "模拟面试" } });
  fireEvent.click(screen.getByText("保存事务"));
  expect(await screen.findByText("材料未自动改期")).toBeTruthy();
  fireEvent.click(screen.getByText("查看本次回执"));
  expect(await screen.findByText("此操作不可撤销。")).toBeTruthy();
  expect(calls.at(-1)).toBe("/api/v1/calendar/receipts/web%2Frcpt");
  expect(screen.queryByText("确认撤销这次安排")).toBeNull();
});


it.each([
  ["tasks.create", "POST", "/api/v1/personal-tasks"],
  ["tasks.update", "PUT", "/api/v1/personal-tasks/item"],
  ["followups.feedback", "POST", "/api/v1/personal-tasks/item/followup/feedback"],
] as const)("G23 重载后通过 %s 仅改开始，遇抢占重显，断流原键重试", async (action, method, path) => {
  const shown = { ...review, reselect: action, changes: [{ ...review.changes[0], task_id: "item" }] };
  const changed = { ...shown, version: 4, display_digest: "digest-4", summary: "备选时段又被占用" };
  const writes: Record<string, unknown>[] = [];
  const resolved = vi.fn();
  vi.stubGlobal("fetch", vi.fn(async (url: string, init: RequestInit = {}) => {
    if (url.endsWith("/reviews?origin=web")) return json({ items: [shown] });
    if (url.endsWith("/reviews/review-1")) return json(shown);
    if (url.endsWith("/presented")) return json({ presented: true });
    if (url === path && init.method === method) {
      writes.push(JSON.parse(String(init.body)));
      if (writes.length === 1) return conflict(changed);
      if (writes.length === 2) throw new Error("连接已中断");
      return json({ ...ok, receipt_id: "saved" });
    }
    throw new Error("未预期请求 " + url);
  }));
  render(<CalendarHistory timezone={timezone} revision={1} onOpen={vi.fn()} onResolved={resolved} />);
  fireEvent.click(await screen.findByText("待确认 · " + review.summary));
  fireEvent.click(await screen.findByText("改选此时段"));
  expect((screen.getByLabelText("改选时刻") as HTMLInputElement).value).toBe("15:30");
  fireEvent.click(screen.getByText("保存新时段"));
  await screen.findByText(/备选时段又被占用 · v4/);
  expect(writes[0]).toEqual({ task_id: action === "tasks.create" ? null : "item",
    review_id: "review-1", review_version: 3, display_digest: "digest-3",
    start: { kind: "datetime", value: alternative.start },
    [action === "followups.feedback" ? "request_id" : "operation_id"]: expect.any(String) });
  await waitFor(() => expect((screen.getByText("改选时间") as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(screen.getByText("改选时间"));
  fireEvent.change(screen.getByLabelText("改选时刻"), { target: { value: "16:00" } });
  fireEvent.click(screen.getByText("保存新时段"));
  await screen.findByText("连接已中断");
  expect(resolved).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText("保存新时段"));
  await waitFor(() => expect(resolved).toHaveBeenCalledWith(expect.objectContaining({ receipt_id: "saved" }), "reselect"));
  expect(writes[1]).toMatchObject({ review_version: 4, display_digest: "digest-4", start: { value: new Date(period.end).toISOString() } });
  expect(writes[2]).toEqual(writes[1]);
});


it("G07 对话中的 UTC 快照按业务时区展示，与事务页一致", async () => {
  const post = vi.fn(async () => json({ presented: true }));
  vi.stubGlobal("fetch", post);
  const shifted: CalendarReview = { ...review, run_id: "chat", origin: "tool", timezone,
    changes: [{ title: "复试", before: null, after: { start: "2026-12-29T07:00:00Z", end: "2026-12-29T08:00:00Z" } }] };
  render(<CalendarReviewCard origin="tool" runId="chat" review={shifted} />);
  await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
  expect(screen.getByText(/新安排 · 2026-12-29 15:00 \+08:00 至 16:00 \+08:00/)).toBeTruthy();
});
it("G23/G29 422 超限保留未截断的输入，不伪造待决卡片或显示成功", async () => {
  const writes: Record<string, unknown>[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith("/settings")) return json({ general: { scheduler_enabled: true } });
    if (url.includes("/personal-tasks?")) return json({ items: [], total: 0, has_more: false, timezone });
    if (url.endsWith("/personal-tasks")) {
      writes.push(JSON.parse(String(init?.body)));
      return json({ error: { code: "review_too_large", message: "待决内容超出 16 KiB 限制" } }, 422);
    }
    throw new Error(url);
  }));
  render(<PersonalTasks onOpenNavigation={vi.fn()} />);
  fireEvent.click(screen.getByText("列表"));
  await waitFor(() => expect((screen.getByText("新建") as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(screen.getByText("新建"));
  const original = "材料".repeat(3000);
  fireEvent.change(screen.getByLabelText("标题"), { target: { value: "整理附件" } });
  fireEvent.change(screen.getByLabelText("说明"), { target: { value: original } });
  fireEvent.click(screen.getByText("保存事务"));
  expect(await screen.findByText("待决内容超出 16 KiB 限制")).toBeTruthy();
  expect((screen.getByLabelText("说明") as HTMLTextAreaElement).value).toBe(original);
  expect(writes).toHaveLength(1);
  expect(writes[0].description).toBe(original);
  expect(screen.queryByLabelText("日程待确认")).toBeNull();
  expect(screen.queryByText("事务已创建")).toBeNull();
});
it("G17/G29 重开走原状态入口，放弃后再次重开使用新操作键，禁止恢复旧提醒和已停止跟进", async () => {
  const ended = { id: "old", version: 9, title: "已结束的计划", description: "", status: "completed", deadline: null, is_overdue: false,
    planning: { kind: "task", scheduled_time: { kind: "datetime", value: period.start }, end_time: { kind: "datetime", value: period.end } },
    reminder_summary: { active_count: 0 } };
  const writes: Record<string, unknown>[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith("/settings")) return json({ general: { scheduler_enabled: true } });
    if (url.includes("/personal-tasks?")) return json({ items: [ended], total: 1, has_more: false, timezone });
    if (url.endsWith("/personal-tasks/old/status")) {
      writes.push(JSON.parse(String(init?.body)));
      return conflict({ ...review, summary: "重开冲突" });
    }
    if (url.endsWith("/presented")) return json({ presented: true });
    if (url.endsWith("/resolve")) return json(ok);
    throw new Error(url);
  }));
  render(<PersonalTasks onOpenNavigation={vi.fn()} />);
  fireEvent.click(screen.getByText("列表"));
  fireEvent.click(await screen.findByText("重新打开"));
  const abandon = await screen.findByText("放弃本次请求") as HTMLButtonElement;
  await waitFor(() => expect(abandon.disabled).toBe(false));
  expect(writes).toEqual([{ expected_version: 9, status: "pending", operation_id: expect.any(String) }]);
  fireEvent.click(abandon);
  await screen.findByText(/已放弃本次请求/);
  fireEvent.click(screen.getByText("重新打开"));
  await screen.findByText("重开冲突 · v3");
  expect(writes).toHaveLength(2);
  expect(writes[1].operation_id).not.toBe(writes[0].operation_id);
});
it("G20/G21 失去回执明细权限清除脱离授权的列表摘要，不可继续撤销", async () => {
  const receipt = { receipt_id: "restricted", summary: "原授权下的回执", changes: review.changes, can_undo: true };
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url.endsWith("/reviews?origin=web")) return json({ items: [] });
    if (url.endsWith("/receipts")) return json({ items: [receipt] });
    if (url.endsWith("/receipts/restricted")) return json({ error: { code: "forbidden", message: "已无权查看" } }, 403);
    throw new Error(url);
  }));
  render(<CalendarHistory timezone={timezone} revision={1} onOpen={vi.fn()} onResolved={vi.fn()} />);
  fireEvent.click(screen.getByText("日程回执与撤销"));
  fireEvent.click(await screen.findByText(/查看撤销范围/));
  expect(await screen.findByText("已无权查看")).toBeTruthy();
  expect(screen.queryByText(/原授权下的回执|模拟面试|确认撤销/)).toBeNull();
});

it("G19/G23/G33 撤销成功丢响应后沿用同一操作键，确认成功才关闭回执", async () => {
  const receipt = { receipt_id: "group", summary: "已保存两项", changes: [...review.changes, { title: "准备", after: alternative }], can_undo: true };
  const operations: unknown[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith("/reviews?origin=web")) return json({ items: [] });
    if (url.endsWith("/receipts/group")) return json(receipt);
    if (url.endsWith("/receipts/group/undo")) {
      operations.push(JSON.parse(String(init?.body)));
      if (operations.length === 1) throw new Error("撤销请求响应丢失");
      return json(ok);
    }
    throw new Error(url);
  }));
  const resolved = vi.fn();
  render(<CalendarHistory receiptId={receipt.receipt_id} timezone={timezone} revision={1} onOpen={vi.fn()} onResolved={resolved} />);
  fireEvent.click(screen.getByText("查看本次回执"));
  fireEvent.click(await screen.findByText("确认撤销这次安排"));
  expect(await screen.findByText("撤销请求响应丢失")).toBeTruthy();
  expect(resolved).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText("确认撤销这次安排"));
  await waitFor(() => expect(resolved).toHaveBeenCalledExactlyOnceWith(ok));
  expect(operations).toEqual([{ operation_id: expect.any(String) }, operations[0]]);
  expect(screen.queryByText("确认撤销这次安排")).toBeNull();
});
