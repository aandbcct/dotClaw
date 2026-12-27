import FullCalendar from "@fullcalendar/react";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { CalendarView } from "./CalendarView";
import { SlotResults } from "./CalendarSummary";
import { PersonalTasks } from "./PersonalTasks";
import { CalendarPreferencesDialog } from "./CalendarPreferencesDialog";
import type { CalendarItem, CalendarRange, CalendarSlots } from "./types";

const timezone = "Asia/Shanghai";
const from = "2026-12-28T00:00:00+08:00", until = "2027-01-04T00:00:00+08:00";
const time = (value: string) => ({ kind: "datetime" as const, value });
const event: CalendarItem = {
  task_id: "t-101", version: 4, title: "跨日会议", kind: "event", status: "pending",
  start: time("2026-12-27T23:00:00+08:00"), end: time("2026-12-28T01:00:00+08:00"),
  deadline: time("2026-12-28T00:30:00+08:00"), busy: true, estimated: false, related_task_id: null,
};
const day = (value: string) => ({ kind: "date" as const, value });
const snapshot: CalendarRange = {
  kind: "calendar_range", timezone, as_of: from, coverage: [{ source: "local", status: "complete", from, until, as_of: from }],
  items: [event, { ...event, task_id: "holiday", title: "全天休假", start: day("2026-12-29"), end: day("2026-12-30") },
    { ...event, task_id: "free", title: "纪念日", busy: false, start: day("2026-12-29"), end: day("2026-12-30") },
    { ...event, task_id: "missing", title: "面试待补", start: day("2026-12-30"), end: null },
    { ...event, task_id: "extra", title: "复习", estimated: true, start: time("2026-12-28T00:30:00+08:00") }],
  deadlines: [event], uncertain: [{ ...event, task_id: "missing", title: "面试待补", start: day("2026-12-30"), end: null, reason: "已报告改期，冲突待处理" }],
};
const candidate = { start: "2026-12-29T16:00:00+08:00", end: "2026-12-29T17:30:00+08:00", reasons: ["连续 90 分钟"] };
const slots: CalendarSlots = { ...snapshot, kind: "calendar_slots", busy: [], free: [{ ...candidate, end: "2026-12-29T18:00:00+08:00" }], candidates: [candidate], reasons: [] };
const response = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

function standardRead(url: string) {
  if (url.endsWith("/settings")) return response({ general: { scheduler_enabled: true } });
  if (url.includes("/personal-tasks?")) return response({ items: [], total: 0, has_more: false, timezone });
  if (url.includes("/calendar/reviews?origin=web")) return response({ items: [] });
  if (url.includes("/calendar?")) return response(snapshot);
  throw new Error("意外请求 " + url);
}
beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-12-28T09:00:00+08:00"));
});
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

it("G01/G03/G04/G19 默认周网格独立请求区间，跨入、全天、透明、重叠、截止、待补分开，点击按原 ID 读取", async () => {
  const calls: URL[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    calls.push(new URL(url, "http://localhost"));
    if (url.endsWith("/personal-tasks/t-101")) return response({
      id: "t-101", version: 5, title: "跨日会议新标题", description: "", status: "pending", deadline: event.deadline,
      planning: { kind: "event", event_time: event.start, end_time: event.end, busy: true, estimated: false, time_text: "跨年", related_task_id: null },
    });
    return standardRead(url);
  }));
  const { container } = render(<PersonalTasks onOpenNavigation={vi.fn()} />);
  expect(screen.getByRole("button", { name: "周视图" }).getAttribute("aria-pressed")).toBe("true");
  expect(await screen.findByText(/仅本地日程/)).toBeTruthy();
  const query = calls.find((url) => url.pathname === "/api/v1/calendar")!.searchParams;
  expect(query.get("from")).toBe("2026-12-28T00:00:00.000+08:00");
  expect(query.get("until")).toBe("2027-01-04T00:00:00.000+08:00");
  expect(query.get("include_ended")).toBe("false");
  expect(screen.getByText(/已报告改期，冲突待处理/)).toBeTruthy();
  expect(within(screen.getByRole("region", { name: "截止" })).getByText(/00:30/)).toBeTruthy();
  expect(container.querySelector(".fc-timeGridWeek-view")).toBeTruthy();
  expect(container.querySelector(".fc")?.textContent).not.toContain("面试待补");
  expect(await screen.findByText("全天休假")).toBeTruthy();
  expect(screen.getByText(/不占用 · 纪念日/)).toBeTruthy();
  expect(screen.getByText(/重叠 · 估时 · 复习/)).toBeTruthy();
  fireEvent.click(screen.getByText(/重叠 · 跨日会议/));
  expect((await screen.findByLabelText("标题") as HTMLInputElement).value).toBe("跨日会议新标题");
  expect(screen.getByText("取消此安排并结束事务")).toBeTruthy();
  expect(calls.filter((url) => url.pathname === "/api/v1/personal-tasks")).toHaveLength(1);
});

it("G02/G05 查空闲只读，选择推荐才进入原编辑器且保存完整半开区间", async () => {
  const bodies: Array<{ url: string; body: Record<string, unknown> }> = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init: RequestInit = {}) => {
    if (init.body) bodies.push({ url, body: JSON.parse(String(init.body)) });
    if (url.endsWith("/calendar/freebusy")) return response(slots);
    if (url.endsWith("/calendar/check")) return response({ kind: "calendar_check", changes: [], risks: [], impacts: [], violations: [], conflicts: [], alternatives: [] });
    if (url.endsWith("/personal-tasks")) return response({ id: "created" });
    return standardRead(url);
  }));
  render(<PersonalTasks onOpenNavigation={vi.fn()} />);
  fireEvent.click(await screen.findByText("查空闲"));
  fireEvent.change(screen.getByLabelText(/所需分钟数/), { target: { value: "90" } });
  fireEvent.click(screen.getByText("查询空闲"));
  expect(await screen.findByText(/空档 · .*16:00.*18:00/)).toBeTruthy();
  expect(screen.getByText("连续 90 分钟")).toBeTruthy();
  expect(bodies).toHaveLength(1);
  expect(bodies[0]).toMatchObject({ url: "/api/v1/calendar/freebusy", body: { duration_minutes: 90 } });
  fireEvent.click(screen.getByText("用这个时段新建"));
  expect((screen.getByLabelText("计划时刻") as HTMLInputElement).value).toBe("16:00");
  fireEvent.change(screen.getByLabelText("标题"), { target: { value: "健身" } });
  expect(screen.getByText(/沿用查询范围/)).toBeTruthy();
  fireEvent.click(screen.getByText("检查影响"));
  await screen.findByLabelText("日程影响预览");
  expect(bodies[1]).toMatchObject({ url: "/api/v1/calendar/check", body: { constraints: bodies[0].body } });
  fireEvent.click(screen.getByText("保存事务"));
  await screen.findByText("事务已创建");
  expect(bodies[2]).toMatchObject({ url: "/api/v1/personal-tasks", body: {
    constraints: bodies[0].body, operation_id: expect.any(String), planning: { scheduled_time: time(candidate.start), end_time: time(candidate.end), estimated: false, busy: true },
  } });
});

it("G07/G23 当地日界跨夏令时，换日晚到的结果不覆盖当前错误，失败不冒充全空", async () => {
  const calls: URL[] = [];
  let finish!: (value: Response) => void;
  vi.stubGlobal("fetch", vi.fn((url: string) => {
    calls.push(new URL(url, "http://localhost"));
    if (calls.length === 1) return new Promise<Response>((resolve) => { finish = resolve; });
    return Promise.resolve(response({ error: { code: "unavailable", message: "暂时不可读" } }, 503));
  }));
  const props = { timezone: "America/New_York", view: "day" as const, revision: 0, onDate: vi.fn(), onOpen: vi.fn(), onSelect: vi.fn() };
  const { rerender } = render(<CalendarView {...props} date="2025-03-09" />);
  rerender(<CalendarView {...props} date="2025-03-10" />);
  expect(await screen.findByText(/日历读取失败/)).toBeTruthy();
  expect(calls[0].searchParams.get("from")).toBe("2025-03-09T00:00:00.000-05:00");
  expect(calls[0].searchParams.get("until")).toBe("2025-03-10T00:00:00.000-04:00");
  await act(async () => { finish(response(snapshot)); });
  expect(screen.queryByText(/仅本地日程/)).toBeNull();
  expect(screen.queryByText(/没有可用空档/)).toBeNull();
});

it("G21 缺页时不展示确定空档和推荐入口", () => {
  render(<SlotResults slots={{ ...slots, coverage: [...slots.coverage, { ...slots.coverage[0], source: "外部", status: "partial" }] }} onOpen={vi.fn()} onSelect={vi.fn()} />);
  expect(screen.getByText(/不能确定空闲/)).toBeTruthy();
  expect(screen.queryByText(/用这个时段新建/)).toBeNull();
  expect(screen.queryByText(/空档 ·/)).toBeNull();
});

it("G05 整周替换保留未编辑窗口、允许 24:00、版本冲突时保留输入并要求重读", async () => {
  const windows = [{ weekday: 1, mode: "allow", start: "19:00", end: "22:00" }, { weekday: 7, mode: "block", start: "16:00", end: "24:00" }];
  const writes: unknown[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    expect(url).toBe("/api/v1/calendar/preferences");
    if (init?.method === "PUT") {
      writes.push(JSON.parse(String(init.body)));
      return response({ error: { code: "version_conflict", message: "冲突" } }, 409);
    }
    return response({ version: 3, timezone, windows });
  }));
  render(<CalendarPreferencesDialog onClose={vi.fn()} onSaved={vi.fn()} />);
  fireEvent.change(await screen.findByLabelText("窗口 1 结束"), { target: { value: "23:00" } });
  fireEvent.click(screen.getByText("保存整周设置"));
  await waitFor(() => expect(writes).toEqual([{ operation_id: expect.any(String), expected_version: 3, timezone, windows: [{ ...windows[0], end: "23:00" }, windows[1]] }]));
  expect(await screen.findByText("重新读取可排窗口")).toBeTruthy();
  expect((screen.getByLabelText("窗口 1 结束") as HTMLInputElement).value).toBe("23:00");
  expect((screen.getByText("保存整周设置") as HTMLButtonElement).disabled).toBe(true);
});
it("G01/G07/G23 切日与前后导航按当地日界读取，网格选择精确起止和全天不由组件写入", async () => {
  const calls: URL[] = [];
  const mount = vi.spyOn(FullCalendar.prototype, "componentDidMount");
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method) throw new Error("选区不应写入");
    if (url.includes("/calendar?")) calls.push(new URL(url, "http://localhost"));
    return standardRead(url);
  }));
  const { container } = render(<PersonalTasks onOpenNavigation={vi.fn()} />);
  await screen.findByText(/仅本地日程/);
  fireEvent.click(screen.getByText("日视图"));
  await waitFor(() => expect(container.querySelector(".fc-timeGridDay-view")).toBeTruthy());
  fireEvent.click(screen.getByText("下一天"));
  await waitFor(() => expect(calls.at(-1)?.searchParams.get("from")).toBe("2026-12-29T00:00:00.000+08:00"));
  await waitFor(() => expect(container.querySelector(".fc-timeGridDay-view")).toBeTruthy());
  const instance = mount.mock.instances.at(-1)! as unknown as FullCalendar;
  act(() => instance.getApi().select({ start: candidate.start, end: candidate.end, allDay: false }));
  expect((screen.getByLabelText("计划时刻") as HTMLInputElement).value).toBe("16:00");
  expect(screen.getByText(/原结束 · .*17:30/)).toBeTruthy();
  fireEvent.click(screen.getByText("关闭"));
  act(() => instance.getApi().select({ start: "2026-12-29", end: "2026-12-30", allDay: true }));
  expect((screen.getByLabelText("安排类型") as HTMLSelectElement).value).toBe("date");
  expect(screen.getByText(/原结束 · 2026-12-30（不含）/)).toBeTruthy();
  expect(calls).toHaveLength(3);
});
it("G07 在周网格拖选回拨区间仍要选择起止的实际偏移", async () => {
  vi.setSystemTime(new Date("2025-11-02T10:00:00-05:00"));
  const mount = vi.spyOn(FullCalendar.prototype, "componentDidMount");
  const writes: unknown[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (url.includes("/personal-tasks?")) return response({ items: [], total: 0, has_more: false, timezone: "America/New_York" });
    if (url.endsWith("/personal-tasks")) {
      writes.push(JSON.parse(String(init?.body)));
      return response({ id: "new-event" });
    }
    return standardRead(url);
  }));
  render(<PersonalTasks onOpenNavigation={vi.fn()} />);
  await screen.findByText(/仅本地日程/);
  const instance = mount.mock.instances.at(-1)! as unknown as FullCalendar;
  act(() => instance.getApi().select({ start: "2025-11-02T01:00:00", end: "2025-11-02T01:30:00", allDay: false }));
  fireEvent.change(screen.getByLabelText("标题"), { target: { value: "核对回拨" } });
  const first = screen.getByLabelText("计划时刻的 UTC 偏移") as HTMLSelectElement;
  const last = screen.getByLabelText("结束时刻的 UTC 偏移") as HTMLSelectElement;
  expect(first.value).toBe("");
  expect(last.value).toBe("");
  fireEvent.click(screen.getByText("保存事务"));
  expect(writes).toHaveLength(0);
  fireEvent.change(first, { target: { value: "-04:00" } });
  fireEvent.change(last, { target: { value: "-05:00" } });
  fireEvent.click(screen.getByText("保存事务"));
  await screen.findByText("事务已创建");
  expect(writes[0]).toMatchObject({ planning: { scheduled_time: time("2025-11-02T01:00:00.000-04:00"), end_time: time("2025-11-02T01:30:00.000-05:00") } });
});
it("G23 同一周后台刷新保持网格位置，切换日期或读取失权时清除旧结果", async () => {
  let step = 0;
  let refresh!: (response: Response) => void;
  vi.stubGlobal("fetch", vi.fn(async () => {
    if (++step === 1) return response(snapshot);
    if (step === 2) return new Promise<Response>((resolve) => { refresh = resolve; });
    return response({ error: { code: "forbidden", message: "权限已变化" } }, 403);
  }));
  const props = { timezone, view: "week" as const, revision: 1, date: "2026-12-28", onDate: vi.fn(), onOpen: vi.fn(), onSelect: vi.fn() };
  const { container, rerender } = render(<CalendarView {...props} />);
  await screen.findByText("全天休假");
  const grid = container.querySelector(".fc");
  rerender(<CalendarView {...props} revision={2} />);
  expect(screen.getByText("正在刷新日程…")).toBeTruthy();
  expect(container.querySelector(".fc")).toBe(grid);
  await act(async () => refresh(response({ ...snapshot, items: [{ ...event, title: "同一安排新标题" }] })));
  expect(await screen.findByText("同一安排新标题")).toBeTruthy();
  expect(container.querySelector(".fc")).toBe(grid);
  expect(screen.queryByText("全天休假")).toBeNull();
  rerender(<CalendarView {...props} revision={3} date="2027-01-05" />);
  expect(screen.queryByText("同一安排新标题")).toBeNull();
  expect(await screen.findByText(/权限已变化/)).toBeTruthy();
  expect(container.querySelector(".fc")).toBeNull();
});
