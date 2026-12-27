import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { PersonalTaskEditor } from "./PersonalTaskEditor";
import { shiftEnd } from "./calendarTime";
import type { PersonalTask, PersonalTaskInput, ReminderRule } from "./types";

const time = (value: string) => ({ kind: "datetime" as const, value });
const day = (value: string) => ({ kind: "date" as const, value });
const task: PersonalTask = {
  id: "t1", title: "旧事务", description: "原说明", status: "pending", version: 8, is_overdue: false,
  deadline: time("2025-11-02T01:42:17.502931-05:00"), created_at: "", updated_at: "", completed_at: null,
  planning: { kind: "task", event_time: null, scheduled_time: time("2025-11-02T01:30:47.5-05:00"), time_text: "回拨以后",
    end_time: time("2025-11-02T03:11:17.123456-05:00"), busy: false, estimated: true, related_task_id: null },
};
function editor(record: PersonalTask | null) {
  const save = vi.fn(async (_input: PersonalTaskInput, _version?: number, _reminder?: ReminderRule) => {});
  render(<PersonalTaskEditor task={record} timezone="America/New_York" pending={false} onBusy={vi.fn()} onResolved={vi.fn()} onReload={vi.fn()} onSave={save} onClose={vi.fn()} />);
  return save;
}
function change(label: string, value: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
}
afterEach(() => vi.unstubAllGlobals());

it("G22/G30 只改标题保留回拨第二次的秒、微秒、偏移、截止、旧引用和安排原文", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ error: { code: "not_found", message: "已删除" } }), { status: 404 })));
  const old = { ...task, planning: { ...task.planning, related_task_id: "old-event" } };
  const save = editor(old);
  expect(await screen.findByText("关联事件已失效")).toBeTruthy();
  expect((screen.getByLabelText("计划时刻的 UTC 偏移") as HTMLSelectElement).value).toBe("-05:00");
  change("标题", "新标题");
  fireEvent.click(screen.getByText("保存事务"));
  expect(save).toHaveBeenCalledExactlyOnceWith({ title: "新标题", description: old.description, deadline: old.deadline, planning: old.planning, operation_id: expect.any(String) }, 8, undefined);
  fireEvent.click(screen.getByText("解除关联"));
  fireEvent.click(screen.getByText("保存事务"));
  expect(save.mock.calls[1][0].planning!.related_task_id).toBeNull();
  expect(save.mock.calls[1][0].operation_id).not.toBe(save.mock.calls[0][0].operation_id);
});

it("G06/G07/G14 新排任务拒绝不存在的时刻，回拨需二选一，按实际时长推进并附执行前提醒", async () => {
  const save = editor(null);
  change("标题", "练习"); change("安排类型", "datetime");
  change("计划日期", "2025-03-09"); change("计划时刻", "02:30");
  change("结束方式", "duration"); change("时长（分钟）", "90"); change("添加提醒", "before_start");
  fireEvent.click(screen.getByText("保存事务"));
  expect(await screen.findByText(/不存在/)).toBeTruthy();
  change("计划日期", "2025-11-02"); change("计划时刻", "01:30");
  fireEvent.click(screen.getByText("保存事务"));
  expect(save).not.toHaveBeenCalled();
  change("计划时刻的 UTC 偏移", "-04:00");
  fireEvent.click(screen.getByText("保存事务"));
  expect(save.mock.calls[0][0].planning).toMatchObject({
    scheduled_time: time("2025-11-02T01:30:00.000-04:00"), end_time: time("2025-11-02T07:00:00.000Z"), estimated: false, busy: true,
  });
  expect(save.mock.calls[0][2]).toEqual({ kind: "before_scheduled", offset_minutes: 30 });
  change("计划时刻的 UTC 偏移", "-05:00");
  fireEvent.click(screen.getByText("保存事务"));
  expect(save.mock.calls[1][0].planning!.end_time).toEqual(time("2025-11-02T08:00:00.000Z"));
});

it("G04/G07 只改开始保留微秒时长，改变精度要求确认结束，清空联动移除估时", async () => {
  const save = editor(task);
  change("计划日期", "2025-11-04"); change("计划时刻", "14:20");
  fireEvent.click(screen.getByText("保存事务"));
  expect(save.mock.calls[0][0].planning?.end_time).toEqual(time("2025-11-04T21:00:29.623456Z"));
  change("安排类型", "date");
  fireEvent.click(screen.getByText("保存事务"));
  expect(await screen.findByText(/请重新指定结束时间/)).toBeTruthy();
  expect(save).toHaveBeenCalledTimes(1);
  change("结束方式", "none");
  fireEvent.click(screen.getByText("保存事务"));
  expect(save.mock.calls[1][0].planning).toMatchObject({ scheduled_time: day("2025-11-04"), end_time: null, estimated: false });
  change("安排类型", "none");
  fireEvent.click(screen.getByText("保存事务"));
  expect(save.mock.calls[2][0].planning).toMatchObject({ scheduled_time: null, end_time: null, estimated: false });
  expect(shiftEnd(day("2025-03-09"), day("2025-03-11"), day("2025-03-31"))).toEqual(day("2025-04-02"));
});

it("G14/G19 事件仅改结束时保留原开始，报告必须显式选择", () => {
  const save = editor({ ...task, planning: { ...task.planning, kind: "event", estimated: false, scheduled_time: null, event_time: task.planning.scheduled_time } });
  change("结束方式", "explicit"); change("结束时刻", "04:00");
  fireEvent.click(screen.getByText("保存事务"));
  expect(save.mock.calls[0][0]).not.toHaveProperty("change_origin");
  expect(save.mock.calls[0][0].planning).toMatchObject({ event_time: task.planning.scheduled_time, end_time: time("2025-11-02T09:00:00.000Z") });
  fireEvent.click(screen.getByLabelText(/对方已改期/));
  fireEvent.click(screen.getByText("保存事务"));
  expect(save.mock.calls[1][0].change_origin).toBe("reported");
});

it("G23 响应中断原草稿可修订，原样重试幂等键不变，参数变化使用新键", async () => {
  const save = editor(null);
  save.mockRejectedValueOnce(new Error("响应中断"));
  change("标题", "原稿");
  fireEvent.click(screen.getByText("保存事务"));
  expect(await screen.findByText("响应中断")).toBeTruthy();
  expect((screen.getByLabelText("标题") as HTMLInputElement).value).toBe("原稿");
  fireEvent.click(screen.getByText("保存事务"));
  await waitFor(() => expect(save.mock.calls[1][0]).toEqual(save.mock.calls[0][0]));
  change("标题", "修订");
  fireEvent.click(screen.getByText("保存事务"));
  expect(save.mock.calls[2][0].operation_id).not.toBe(save.mock.calls[0][0].operation_id);
});
it("G19 已有事件提前先按 ID 和版本读取准备项影响，预览不提供确认，下一次保存才写", async () => {
  const event = { ...task, planning: { ...task.planning, kind: "event" as const, busy: true, estimated: false, scheduled_time: null, event_time: task.planning.scheduled_time } };
  const save = editor(event);
  const checks: Record<string, unknown>[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init: RequestInit) => {
    expect(url).toBe("/api/v1/calendar/check");
    checks.push(JSON.parse(String(init.body)));
    return new Response(JSON.stringify({ kind: "calendar_check", changes: [], conflicts: [], risks: [], alternatives: [], violations: [], impacts: ["准备事项“复习”晚于新事件，未自动改期"] }));
  }));
  change("事件日期", "2025-10-31");
  fireEvent.click(screen.getByText("保存事务"));
  expect(await screen.findByText(/准备事项“复习”晚于新事件/)).toBeTruthy();
  expect(checks).toEqual([{ changes: [{ action: "update", task_id: "t1", expected_version: 8, patch: {
    title: event.title, deadline: event.deadline!.value, planning: expect.objectContaining({ kind: "event", event_time: time("2025-10-31T05:30:00.000Z") }),
  } }] }]);
  expect(save).not.toHaveBeenCalled();
  expect(screen.queryByText("接受这版变更")).toBeNull();
  fireEvent.click(screen.getByText("保存事务"));
  await waitFor(() => expect(save).toHaveBeenCalledOnce());
  expect(checks).toHaveLength(1);
});

it("G03 新建预检只发拟议区间，冲突展示不能代替原动作或正式待决", async () => {
  const save = editor(null);
  const checks: unknown[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init: RequestInit) => {
    expect(url).toBe("/api/v1/calendar/check");
    checks.push(JSON.parse(String(init.body)));
    return new Response(JSON.stringify({ kind: "calendar_check", changes: [], conflicts: [{ task_id: "other", title: "会面", start: "2026-12-28T10:59:00-05:00", end: "2026-12-28T11:00:00-05:00" }], risks: [], alternatives: [], violations: [], impacts: [] }));
  }));
  change("标题", "通话"); change("安排类型", "datetime"); change("计划日期", "2026-12-28");
  change("计划时刻", "10:59"); change("结束方式", "duration"); change("时长（分钟）", "60");
  fireEvent.click(screen.getByText("检查影响"));
  expect(await screen.findByText(/与「会面」重叠 · .*10:59.*11:00/)).toBeTruthy();
  expect(checks).toEqual([{ changes: [{ action: "create", row: 1, title: "通话", deadline: null, planning: expect.any(Object) }] }]);
  expect(save).not.toHaveBeenCalled();
  expect(screen.queryByText("保留所列重叠及风险")).toBeNull();
  change("计划时刻", "11:00");
  expect(screen.queryByText(/与「会面」重叠/)).toBeNull();
});
it("G30 已结束的旧事件可改绑另一活动事件，保留时间原文与原时长", async () => {
  const newEvent = { id: "ev2", title: "周三考试", status: "pending", planning: { kind: "event", event_time: day("2025-11-05") } };
  const fetchMock = vi.fn(async (url: string) => {
    if (url.endsWith("/personal-tasks/old")) return Response.json({ ...newEvent, status: "completed" });
    if (url.endsWith("/personal-tasks/ev2")) return Response.json(newEvent);
    if (url.includes("/personal-tasks?")) return Response.json({ items: [newEvent, task], has_more: false });
    throw new Error("意外请求 " + url);
  });
  vi.stubGlobal("fetch", fetchMock);
  const save = editor({ ...task, planning: { ...task.planning, related_task_id: "old" } });
  await screen.findByText("关联事件已失效");
  fireEvent.click(screen.getByText("改绑事件"));
  change("事件关键词", "考试");
  fireEvent.click(screen.getByText("查找事件"));
  fireEvent.click(await screen.findByText(/周三考试 · 2025-11-05/));
  await screen.findByText(/· 周三考试/);
  expect(screen.queryByText("关联事件已失效")).toBeNull();
  fireEvent.click(screen.getByText("保存事务"));
  expect(save.mock.calls[0][0].planning).toEqual({ ...task.planning, related_task_id: "ev2" });
});


it("G09 从空闲候选切回未安排后，不再携带自动选时约束", async () => {
  const save = vi.fn();
  const interval = { start: "2026-12-29T16:00:00+08:00", end: "2026-12-29T17:30:00+08:00",
    constraints: { from: "2026-12-29T13:00:00+08:00", until: "2026-12-29T18:00:00+08:00", duration_minutes: 90 } };
  render(<PersonalTaskEditor task={null} interval={interval} timezone="Asia/Shanghai" pending={false}
    onBusy={vi.fn()} onResolved={vi.fn()} onReload={vi.fn()} onSave={save} onClose={vi.fn()} />);
  change("标题", "健身"); change("安排类型", "none");
  expect(screen.queryByText(/沿用查询范围/)).toBeNull();
  fireEvent.click(screen.getByText("保存事务"));
  await waitFor(() => expect(save).toHaveBeenCalledOnce());
  expect(save.mock.calls[0][0].constraints).toBeUndefined();
  expect(save.mock.calls[0][0].planning.scheduled_time).toBeNull();
});
