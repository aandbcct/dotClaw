import { render, screen, waitFor } from "@testing-library/react";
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
    arrangement: { status: "active", stop_reason: null, agreement: "每周检查进度", source, waiting: "checkpoint", checkpoints: [{ id: "checkpoint-1", kind: "progress", at: "2026-11-28T09:00:00Z", purpose: "检查进度", basis_ref: "task:deadline", explicit_time: true }], next_check_at: "2026-11-28T09:00:00Z", contact_after: null, min_contact_interval_minutes: null, consecutive_not_done: 0, version: 3 },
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
  expect(await screen.findByText("主动跟进已停止")).toBeTruthy();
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
