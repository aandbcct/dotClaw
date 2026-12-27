import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ReminderEditor } from "./ReminderEditor";
import type { PersonalTask } from "./types";

afterEach(() => vi.useRealTimers());

const makeTask = (deadline: PersonalTask["deadline"]): PersonalTask => ({ id: "task-1", title: "准备评审", description: "", status: "pending", deadline, planning: { kind: "task", event_time: null, scheduled_time: null, time_text: "", related_task_id: null }, created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z", completed_at: null, version: 1, is_overdue: false });
const common = { reminder: null, timezone: "Asia/Shanghai", pending: false, onReload: undefined, onClose: () => undefined };

describe("提醒时间快捷项", () => {
  it("当地今天15点已过时禁用该快捷项", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-11-20T08:01:00Z"));
    render(<ReminderEditor {...common} task={makeTask(null)} onSave={async () => undefined} />);
    expect((screen.getByRole("button", { name: "今天 15:00" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("明天快捷项按应用时区跨年，并在切换规则后显示有效日期字段", () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-12-31T15:00:00Z"));
    const onSave = vi.fn(async () => undefined);
    render(<ReminderEditor {...common} task={makeTask(null)} onSave={onSave} />);
    fireEvent.click(screen.getByRole("button", { name: "明天 09:00" }));
    expect((screen.getByLabelText("触发日期") as HTMLInputElement).value).toBe("2027-01-01");
    expect((screen.getByLabelText("触发时刻") as HTMLInputElement).value).toBe("09:00");
    fireEvent.change(screen.getByLabelText("提醒规则"), { target: { value: "daily" } });
    expect(screen.queryByLabelText("触发日期")).toBeNull();
    fireEvent.change(screen.getByLabelText("提醒规则"), { target: { value: "at" } });
    expect((screen.getByLabelText("触发日期") as HTMLInputElement).value).toBe("2027-01-01");
  });

  it("日期截止快捷项保存为随截止日变化的规则且时间仍可编辑", async () => {
    const user = userEvent.setup();
    const onSave = vi.fn(async () => undefined);
    render(<ReminderEditor {...common} task={makeTask({ kind: "date", value: "2026-03-01" })} onSave={onSave} />);
    await user.click(screen.getByRole("button", { name: "截止前1天（每天09:00）" }));
    expect((screen.getByLabelText("提前天数") as HTMLInputElement).value).toBe("1");
    const localTime = screen.getByLabelText(/当地时间 · Asia\/Shanghai/) as HTMLInputElement;
    expect(localTime.value).toBe("09:00");
    fireEvent.change(localTime, { target: { value: "10:30" } });
    await user.click(screen.getByRole("button", { name: "保存提醒" }));
    expect(onSave).toHaveBeenCalledWith({ kind: "before_date", days_before: 1, local_time: "10:30" }, undefined);
  });

  it("日期时间截止快捷项保存为24小时前的相对规则", async () => {
    const user = userEvent.setup();
    const onSave = vi.fn(async () => undefined);
    render(<ReminderEditor {...common} task={makeTask({ kind: "datetime", value: "2026-04-01T00:30:00Z" })} onSave={onSave} />);
    await user.click(screen.getByRole("button", { name: "截止前1天（提前24小时）" }));
    expect((screen.getByLabelText("提前数量") as HTMLInputElement).value).toBe("1");
    expect((screen.getByLabelText("提前单位") as HTMLSelectElement).value).toBe("days");
    await user.click(screen.getByRole("button", { name: "保存提醒" }));
    expect(onSave).toHaveBeenCalledWith({ kind: "before_deadline", offset_minutes: 1440 }, undefined);
  });

  it("只允许事件具体时刻选择事件前提醒并保存相对分钟数", async () => {
    const onSave = vi.fn(async () => undefined);
    const task = { ...makeTask(null), planning: { kind: "event" as const, event_time: { kind: "datetime" as const, value: "2026-04-01T00:30:00Z" }, scheduled_time: null, time_text: "早上", related_task_id: null } };
    render(<ReminderEditor {...common} task={task} onSave={onSave} />);
    await userEvent.setup().selectOptions(screen.getByLabelText("提醒规则"), "before_event");
    fireEvent.change(screen.getByLabelText("提前数量"), { target: { value: "2" } });
    fireEvent.change(screen.getByLabelText("提前单位"), { target: { value: "hours" } });
    await userEvent.setup().click(screen.getByRole("button", { name: "保存提醒" }));
    expect(onSave).toHaveBeenCalledWith({ kind: "before_event", offset_minutes: 120 }, undefined);
  });
});

it("G14/G15 仅精确计划任务可设置执行前提醒，允许提前零分钟", async () => {
  const onSave = vi.fn(async () => undefined);
  const task = makeTask(null);
  task.planning.scheduled_time = { kind: "date", value: "2026-12-30" };
  const { rerender } = render(<ReminderEditor {...common} task={task} onSave={onSave} />);
  expect((screen.getByRole("option", { name: "执行前" }) as HTMLOptionElement).disabled).toBe(true);
  const scheduled = { ...task, planning: { ...task.planning, scheduled_time: { kind: "datetime" as const, value: "2026-12-30T08:00:00Z" } } };
  rerender(<ReminderEditor {...common} task={scheduled} onSave={onSave} />);
  fireEvent.change(screen.getByLabelText("提醒规则"), { target: { value: "before_scheduled" } });
  fireEvent.click(screen.getByText("保存提醒"));
  expect(onSave).toHaveBeenCalledExactlyOnceWith({ kind: "before_scheduled", offset_minutes: 0 }, undefined);
});
