import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { FollowupDetails } from "./FollowupDetails";
import type { FollowupDetail, FollowupSource } from "./types";

afterEach(() => vi.unstubAllGlobals());

it("设置、记录反馈和停止跟进时使用真实版本与稳定请求 ID", async () => {
  const source: FollowupSource = { kind: "web_input", recorded_at: "2026-11-27T08:00:00Z", session_id: "personal-assistant", input_message_id: null, run_id: null, request_id: "request-source", task_version: 1 };
  const activeDetail: FollowupDetail = {
    task: { id: "task-1", title: "验收事务", description: "", status: "pending", deadline_kind: null, deadline: null, event_time_kind: null, event_time: null, scheduled_time_kind: null, scheduled_time: null, time_text: "", version: 2 },
    progress: null,
    arrangement: { status: "active", stop_reason: null, agreement: "每周检查进度", source, waiting: "checkpoint", checkpoints: [{ id: "checkpoint-1", kind: "progress", at: "2026-11-28T09:00:00Z", purpose: "检查进度", basis_ref: "task:deadline", explicit_time: true }], next_check_at: "2026-11-28T09:00:00Z", contact_after: null, min_contact_interval_minutes: null, consecutive_not_done: 0, version: 3, mode: "explicit", discovery_basis: null, next_action_reason: "等下一步进展", review_basis: null, review_count: 0, next_contact: null },
    recent_contacts: [], recent_error: null,
  };
  let detail: FollowupDetail | null = null;
  const writes: Array<{ url: string; method: string; body: Record<string, unknown> }> = [];
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input), method = init?.method || "GET";
    if (url.endsWith("/personal-tasks/task-1/followup") && method === "GET") return new Response(JSON.stringify({ followup: detail }));
    if (url.endsWith("/personal-tasks/task-1/followup") && method === "PUT") {
      const body = JSON.parse(String(init?.body)) as Record<string, unknown>; writes.push({ url, method, body }); detail = activeDetail;
      return new Response(JSON.stringify({ outcome: "succeeded" }));
    }
    if (url.endsWith("/followup/feedback") || url.endsWith("/followup/stop")) {
      const body = JSON.parse(String(init?.body)) as Record<string, unknown>; writes.push({ url, method, body });
      detail = url.endsWith("/followup/stop") ? { ...activeDetail, arrangement: { ...activeDetail.arrangement!, status: "stopped", stop_reason: "user_stopped" } } : activeDetail;
      return new Response(JSON.stringify({ outcome: "succeeded" }));
    }
    throw new Error(`未预期请求：${method} ${url}`);
  });
  vi.stubGlobal("fetch", fetchMock);
  const onChanged = vi.fn();
  const user = userEvent.setup();
  render(<FollowupDetails taskId="task-1" taskVersion={1} taskStatus="pending" timezone="Asia/Shanghai" schedulerEnabled={true} onChanged={onChanged} />);
  await user.click(screen.getByRole("button", { name: "跟进设置" }));
  await user.type(await screen.findByLabelText("跟进约定"), "每周检查进度");
  await user.click(screen.getByRole("button", { name: "开启跟进" }));
  await waitFor(() => expect(writes).toHaveLength(1));
  expect(writes[0].body).toMatchObject({ task_id: "task-1", expected_task_version: 1, expected_followup_version: null, agreement: "每周检查进度" });
  expect(typeof writes[0].body.request_id).toBe("string");
  expect(onChanged).toHaveBeenCalledOnce();

  await user.click(await screen.findByText("记录进展"));
  await user.type(screen.getByLabelText("进展"), "已经完成第一步");
  await user.type(screen.getByLabelText("阻碍（可选）"), "等待对方反馈");
  await user.click(screen.getByRole("button", { name: "保存进展" }));
  await waitFor(() => expect(writes).toHaveLength(2));
  expect(writes[1].body).toMatchObject({ expected_task_version: 2, expected_followup_version: 3, summary: "已经完成第一步", blocker: "等待对方反馈" });

  await user.click(await screen.findByRole("button", { name: "停止跟进" }));
  await waitFor(() => expect(writes).toHaveLength(3));
  expect(writes[2].url).toContain("/followup/stop");
  expect(writes[2].body).toMatchObject({ expected_task_version: 2, expected_followup_version: 3 });
  expect(await screen.findByText(/已委托持续跟进 · 已停止/)).toBeTruthy();
});

it("已结束事务且没有安排时不显示开启跟进表单", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ followup: null }))));
  const user = userEvent.setup();
  render(<FollowupDetails taskId="task-1" taskVersion={4} taskStatus="completed" timezone="Asia/Shanghai" schedulerEnabled={true} onChanged={() => undefined} />);
  await user.click(screen.getByRole("button", { name: "跟进设置" }));
  await waitFor(() => expect(fetch).toHaveBeenCalled());
  await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
  expect(screen.queryByLabelText("跟进约定")).toBeNull();
});

it("修改或取消明确联系并清除阻碍时提交显式字段", async () => {
  const localSource: FollowupSource = { kind: "web_input", recorded_at: "2026-11-27T08:00:00Z", session_id: null, input_message_id: null, run_id: null, request_id: "request-source", task_version: 2 };
  const initial: FollowupDetail = {
    task: { id: "task-1", title: "验收事务", description: "", status: "pending", deadline_kind: null, deadline: null, event_time_kind: null, event_time: null, scheduled_time_kind: null, scheduled_time: null, time_text: "", version: 2 },
    progress: { id: "progress-1", sequence: 1, summary: "等待笔试结果", blocker: "材料未齐", report: "updated", source: localSource, quote: "等待结果", created_at: "2026-11-27T08:00:00Z", operation_key: "operation-1" },
    arrangement: { status: "active", stop_reason: null, agreement: "等待成绩", source: localSource, waiting: "checkpoint", checkpoints: [], next_check_at: null, contact_after: "2030-01-03T07:00:00Z", min_contact_interval_minutes: null, consecutive_not_done: 0, version: 3, mode: "observed", discovery_basis: "event:task-1:date:2030-01-02", next_action_reason: "等待成绩反馈", review_basis: "progress:progress-1", review_count: 1, next_contact: { at: "2030-01-03T06:00:00Z", purpose: "确认成绩进度" } },
    recent_contacts: [],
    recent_error: null,
  };
  let detail: FollowupDetail = initial;
  const writes: Array<Record<string, unknown>> = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/personal-tasks/task-1/followup") && !init?.method) return new Response(JSON.stringify({ followup: detail }));
    if (url.endsWith("/followup/feedback")) {
      const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
      writes.push(body);
      const progress = body.blocker === null ? { ...detail.progress!, blocker: null } : detail.progress;
      const nextContact = "next_contact" in body ? body.next_contact as { at: string; purpose: string } | null : detail.arrangement!.next_contact;
      const contactAfter = "contact_after" in body ? body.contact_after as string | null : detail.arrangement!.contact_after;
      detail = { ...detail, progress, arrangement: { ...detail.arrangement!, version: detail.arrangement!.version + 1, next_contact: nextContact, contact_after: contactAfter } };
      return new Response(JSON.stringify({ outcome: "succeeded" }));
    }
    throw new Error(`未预期请求：${url}`);
  }));
  const user = userEvent.setup();
  render(<FollowupDetails taskId="task-1" taskVersion={2} taskStatus="pending" timezone="Asia/Shanghai" schedulerEnabled={true} onChanged={() => undefined} />);
  await user.click(screen.getByRole("button", { name: "跟进设置" }));
  expect(await screen.findByText(/事件后主动关注/)).toBeTruthy();
  expect(screen.getByText("等待成绩反馈").closest("p")?.textContent).toContain("下一步：");
  await user.click(screen.getByRole("button", { name: "委托持续跟进" }));
  expect(screen.getByLabelText("持续跟进约定")).toBeTruthy();
  expect(screen.getByText("此操作将从事件后主动关注改为委托持续跟进，现有联系时间保持。")).toBeTruthy();
  expect(screen.getByRole("button", { name: "确认委托持续跟进" })).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "取消修改" }));
  await user.click(await screen.findByText("调整下次联系"));
  fireEvent.change(screen.getByLabelText("下次联系日期"), { target: { value: "2030-01-04" } });
  fireEvent.change(screen.getByLabelText("下次联系时刻"), { target: { value: "14:30" } });
  await user.clear(screen.getByLabelText("联系目的"));
  await user.type(screen.getByLabelText("联系目的"), "确认成绩是否公布");
  await user.click(screen.getByRole("button", { name: "保存联系时间" }));
  await waitFor(() => expect(writes).toHaveLength(1));
  expect(writes[0].next_contact).toEqual({ at: "2030-01-04T06:30:00.000Z", purpose: "确认成绩是否公布" });
  expect(writes[0].contact_after).toBe(initial.arrangement!.contact_after);

  await user.click(await screen.findByRole("button", { name: "清除最早可联系下限" }));
  await user.click(screen.getByRole("button", { name: "保存联系时间" }));
  await waitFor(() => expect(writes).toHaveLength(2));
  expect(writes[1]).toHaveProperty("contact_after", null);
  expect(writes[1].next_contact).toEqual(writes[0].next_contact);

  await user.click(await screen.findByRole("button", { name: "取消这次联系" }));
  await waitFor(() => expect(writes).toHaveLength(3));
  expect(writes[2]).toHaveProperty("next_contact", null);

  await user.click(await screen.findByRole("button", { name: "已解除阻碍" }));
  await waitFor(() => expect(writes).toHaveLength(4));
  expect(writes[3]).toHaveProperty("blocker", null);
});

it("事务版本外部更新时刷新事实但保留跟进说明草稿", async () => {
  const localSource: FollowupSource = { kind: "web_input", recorded_at: "2026-11-27T08:00:00Z", session_id: null, input_message_id: null, run_id: null, request_id: "request-source", task_version: 2 };
  const makeDetail = (version: number, agreement: string): FollowupDetail => ({
    task: { id: "task-1", title: "验收事务", description: "", status: "pending", deadline_kind: null, deadline: null, event_time_kind: null, event_time: null, scheduled_time_kind: null, scheduled_time: null, time_text: "", version },
    progress: null,
    arrangement: { status: "active", stop_reason: null, agreement, source: localSource, waiting: "checkpoint", checkpoints: [], next_check_at: null, contact_after: null, min_contact_interval_minutes: null, consecutive_not_done: 0, version, mode: "explicit", discovery_basis: null, next_action_reason: `版本 ${version} 的安排`, review_basis: null, review_count: 0, next_contact: null },
    recent_contacts: [],
    recent_error: null,
  });
  let detail = makeDetail(2, "原说明");
  const fetchMock = vi.fn(async () => new Response(JSON.stringify({ followup: detail })));
  vi.stubGlobal("fetch", fetchMock);
  const user = userEvent.setup();
  const view = render(<FollowupDetails taskId="task-1" taskVersion={2} taskStatus="pending" timezone="Asia/Shanghai" schedulerEnabled={true} onChanged={() => undefined} />);
  await user.click(screen.getByRole("button", { name: "跟进设置" }));
  await screen.findByText(/版本 2 的安排/);
  await user.click(screen.getByRole("button", { name: "修改跟进说明" }));
  const agreement = screen.getByLabelText("跟进说明");
  await user.clear(agreement);
  await user.type(agreement, "用户正在编辑的说明");

  detail = makeDetail(3, "外部已更新说明");
  view.rerender(<FollowupDetails taskId="task-1" taskVersion={3} taskStatus="pending" timezone="Asia/Shanghai" schedulerEnabled={true} onChanged={() => undefined} />);
  await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
  expect((screen.getByLabelText("跟进说明") as HTMLTextAreaElement).value).toBe("用户正在编辑的说明");
  expect(screen.getByText(/版本 3 的安排/)).toBeTruthy();
});

it("G18/G28 反馈以双版本一次提交原进展、执行、联系。409 后按展示版本确认，不重发或污染原进展", async () => {
  const feedback = {
    task: { id: "t1", version: 4 }, progress: null, recent_contacts: [],
    arrangement: { status: "active", agreement: "检查材料", version: 3, checkpoints: [], next_contact: null, contact_after: null },
  };
  const review = {
    request_id: "review-feedback", version: 2, display_digest: "display", origin: "web", summary: "材料改期冲突",
    changes: [{ title: "材料", after: { start: "2026-12-29T15:00:00+08:00", end: "2026-12-29T15:30:00+08:00" } }],
    conflicts: [{ task_id: "other", title: "组会", start: "2026-12-29T15:00:00+08:00", end: "2026-12-29T15:30:00+08:00" }],
    risks: [], alternatives: [], decisions: ["accept_overlap", "abandon"],
  };
  const writes: Array<{ url: string; body: Record<string, unknown> }> = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (!init?.method) return new Response(JSON.stringify({ followup: feedback }));
    writes.push({ url, body: JSON.parse(String(init.body)) });
    if (url.endsWith("/followup/feedback")) return new Response(JSON.stringify({ error: { code: "calendar_conflict", message: "冲突", details: review } }), { status: 409 });
    if (url.endsWith("/presented")) return new Response(JSON.stringify({ presented: true }));
    if (url.endsWith("/resolve")) return new Response(JSON.stringify({ outcome: "succeeded" }));
    throw new Error("未预期请求 " + url);
  }));
  const onChanged = vi.fn();
  render(<FollowupDetails taskId="t1" taskVersion={4} taskKind="task" taskStatus="pending" timezone="Asia/Shanghai" schedulerEnabled onChanged={onChanged} />);
  fireEvent.click(screen.getByText("跟进设置"));
  fireEvent.click(await screen.findByText("记录进展"));
  fireEvent.click(screen.getByLabelText("同时调整执行时间"));
  fireEvent.click(screen.getByLabelText("同时约定下次联系"));
  for (const [label, value] of [["进展", "材料交了一半"], ["反馈执行日期", "2026-12-29"], ["反馈执行时刻", "15:00"],
    ["反馈联系日期", "2026-12-30"], ["反馈联系时刻", "09:00"], ["本次联系目的", "再问材料"]]) {
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
  }
  fireEvent.click(screen.getByText("保存进展"));
  const accept = await screen.findByText("保留所列重叠及风险") as HTMLButtonElement;
  await waitFor(() => expect(accept.disabled).toBe(false));
  expect(onChanged).not.toHaveBeenCalled();
  expect(writes[0].body).toEqual({
    task_id: "t1", expected_task_version: 4, expected_followup_version: 3, request_id: expect.any(String),
    report: "updated", summary: "材料交了一半", source_quote: "材料交了一半",
    scheduled_time: { kind: "datetime", value: "2026-12-29T07:00:00.000Z" },
    next_contact: { at: "2026-12-30T01:00:00.000Z", purpose: "再问材料" },
  });
  fireEvent.click(accept);
  await waitFor(() => expect(onChanged).toHaveBeenCalledOnce());
  expect(writes.map((entry) => entry.url)).toEqual(["/api/v1/personal-tasks/t1/followup/feedback", "/api/v1/calendar/reviews/review-feedback/presented", "/api/v1/calendar/resolve"]);
  expect(writes[2].body).toEqual({ operation_id: expect.any(String), request_id: "review-feedback", expected_version: 2, display_digest: "display", decision: "accept_overlap" });
  expect(writes[2].body.operation_id).not.toBe(writes[0].body.request_id);
});

it.each([false, true])("桌面设置跟进只在没有计划和截止时要求首次检查时间，有截止 %s", async (scheduled) => {
  const writes: unknown[] = [];
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) => {
    if (init?.method === "PUT") {
      writes.push(JSON.parse(String(init.body)));
      return Response.json({ outcome: "succeeded" });
    }
    return Response.json({ followup: null });
  }));
  render(<FollowupDetails taskId="task-1" taskVersion={2} taskStatus="pending" timezone="Asia/Shanghai"
    desktopTask={{ title: "检查录屏", deadline: scheduled ? { kind: "date", value: "2099-12-01" } : null,
      planning: { kind: "task", event_time: null, scheduled_time: null, time_text: "", related_task_id: null } }}
    schedulerEnabled onChanged={vi.fn()} />);
  fireEvent.click(screen.getByRole("button", { name: "设置跟进" }));
  fireEvent.change(await screen.findByLabelText("跟进约定"), { target: { value: "检查能否正常播放" } });
  const save = screen.getByRole("button", { name: "开启跟进" }) as HTMLButtonElement;
  expect(save.disabled).toBe(!scheduled);
  if (scheduled) expect(screen.queryByLabelText(/首次检查时间/)).toBeNull();
  else {
    const input = screen.getByLabelText(/首次检查时间/);
    fireEvent.change(input, { target: { value: "2000-01-01T09:00" } });
    fireEvent.click(save);
    expect(screen.getByRole("alert").textContent).toContain("将来");
    expect(writes).toHaveLength(0);
    fireEvent.change(input, { target: { value: "2099-12-01T16:00" } });
  }
  fireEvent.click(save);
  await waitFor(() => expect(writes).toHaveLength(1));
  if (scheduled) expect(writes[0]).not.toHaveProperty("first_checkpoint");
  else expect(writes[0]).toMatchObject({ expected_task_version: 2, first_checkpoint: {
    at: "2099-12-01T08:00:00.000Z", kind: "progress", explicit_time: true,
  } });
});

it("桌面开启跟进未收到结果时只能按原请求重试", async () => {
  const writes: { request_id: string }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) => {
    if (init?.method !== "PUT") return Response.json({ followup: null });
    writes.push(JSON.parse(String(init.body)));
    if (writes.length === 1) throw new TypeError("连接中断");
    return Response.json({ outcome: "succeeded" });
  }));
  const changed = vi.fn();
  render(<FollowupDetails taskId="task-1" taskVersion={2} taskStatus="pending" timezone="Asia/Shanghai"
    desktopTask={{ title: "检查录屏", deadline: null,
      planning: { kind: "task", event_time: null, scheduled_time: null, time_text: "", related_task_id: null } }}
    schedulerEnabled onChanged={changed} />);
  fireEvent.click(screen.getByRole("button", { name: "设置跟进" }));
  fireEvent.change(await screen.findByLabelText("跟进约定"), { target: { value: "检查能否正常播放" } });
  fireEvent.change(screen.getByLabelText(/首次检查时间/), { target: { value: "2099-12-01T16:00" } });
  const save = screen.getByRole("button", { name: "开启跟进" }) as HTMLButtonElement;
  fireEvent.click(save);
  const retry = await screen.findByRole("button", { name: /重试：保存跟进约定/ });
  expect(save.disabled).toBe(true);
  fireEvent.submit(save.form!);
  expect(writes).toHaveLength(1);
  fireEvent.click(retry);
  await waitFor(() => expect(changed).toHaveBeenCalledOnce());
  expect(writes[0].request_id).toBeTruthy();
  expect(writes).toEqual([writes[0], writes[0]]);
});
