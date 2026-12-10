import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { BackgroundTaskDetail } from "./BackgroundTaskDetail";
import type { BackgroundExecution, BackgroundJobDetail } from "./types";

const timestamp = "2026-12-08T01:00:00Z";
const job: BackgroundJobDetail["job"] = {
  id: "job-1", version: 1, lifecycle: "active", created_at: timestamp, updated_at: timestamp,
  title: "每日汇总", objective: "汇总资料", instructions: "", expected_output: "", constraints: [], input_refs: [],
  source: { entry: "assistant", session_id: null, run_id: null, call_id: null }, task_id: null,
  schedule: { kind: "daily", local_time: "09:00", timezone: "Asia/Shanghai" }, valid_until: null,
  occurrence_ttl_seconds: null, continuity: "independent", context_epoch: 1, notification_mode: "each",
  next_fire_at: timestamp, blocked_execution_id: null,
};
const base: BackgroundExecution = {
  id: "execution-1", job_id: job.id, job_version: 1, context_epoch: 1, created_at: timestamp, updated_at: timestamp,
  trigger_kind: "scheduled", scheduled_first_at: timestamp, scheduled_last_at: timestamp, state: "dispatched",
  run_id: "run-1", previous_execution_id: null, effective_deadline: null, timeout_at: null, started_at: timestamp,
  settled_at: null, outcome: null, stop_reason: null, result: null, raw_final_text: null, error_code: null,
  error_message: null, cancel_requested_at: null, artifacts: [], child_run_ids: [],
};
const props = { jobId: job.id, executionId: null, onBack: vi.fn(), onSelectExecution: vi.fn(), onOpenTask: vi.fn(), onOpenNavigation: vi.fn(), onOpenSourceSession: vi.fn() };
afterEach(() => vi.unstubAllGlobals());
const json = (body: unknown) => new Response(JSON.stringify(body), { headers: { "Content-Type": "application/json" } });

function setup(initial: BackgroundExecution) {
  let execution = initial;
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/cancel")) return json({ execution_id: execution.id, run_id: execution.run_id, status: "requested" });
    if (url.endsWith("/stop")) return json({ ...job, lifecycle: "stopped", version: 2 });
    if (url.includes("/executions?")) return json({ items: execution.job_id === job.id ? [execution] : [], next_before_id: null });
    if (url.includes("/background/executions/")) return json(execution);
    if (url.endsWith(`/jobs/${job.id}`)) return json({ job, latest_execution: { id: execution.id, state: execution.state, outcome: execution.outcome, created_at: timestamp }, task_title: null });
    throw new Error(`未预期的请求：${init?.method || "GET"} ${url}`);
  });
  vi.stubGlobal("fetch", fetch);
  return { fetch, replace: (next: BackgroundExecution) => { execution = next; } };
}

describe("PA5 后台执行详情契约", () => {
  it("停止本次执行与停止未来安排分别调用，受理不冒充终态", async () => {
    const api = setup(base);
    render(<BackgroundTaskDetail {...props} />);
    fireEvent.click(await screen.findByRole("button", { name: "停止本次执行" }));
    await screen.findByText("停止请求已登记，正在等待执行事实更新。");
    expect(api.fetch.mock.calls.filter(([url]) => String(url).endsWith("/cancel"))).toHaveLength(1);
    expect(api.fetch.mock.calls.some(([url]) => String(url).endsWith("/stop"))).toBe(false);
    expect(screen.queryByRole("heading", { name: "本次执行 · 已取消" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "停止未来安排" }));
    await waitFor(() => expect(api.fetch.mock.calls.some(([url]) => String(url).endsWith("/stop"))).toBe(true));
  });

  it("错链执行不展示且禁用管理操作", async () => {
    setup({ ...base, job_id: "other-job" });
    render(<BackgroundTaskDetail {...props} executionId={base.id} />);
    expect(await screen.findByRole("alert")).toHaveProperty("textContent", expect.stringContaining("不属于当前后台任务"));
    expect(screen.queryByRole("heading", { name: /本次执行/ })).toBeNull();
    expect(screen.getByRole("button", { name: "停止未来安排" })).toHaveProperty("disabled", true);
  });

  it("失败执行仍展示部分文件和无法解析的原文", async () => {
    setup({ ...base, state: "settled", outcome: "failed", raw_final_text: "不合法结果", artifacts: [{ id: "artifact-1", execution_id: base.id, relative_path: "report.html", display_name: "报告.html", mime_type: "text/html", size_bytes: 12, sha256: "abc", created_at: timestamp }] });
    render(<BackgroundTaskDetail {...props} />);
    expect(await screen.findByRole("link", { name: "报告.html" })).toHaveProperty("pathname", "/api/v1/background/artifacts/artifact-1/download");
    expect(screen.getByText("不合法结果")).toBeTruthy();
    expect(document.querySelector("iframe")).toBeNull();
  });

  it("周期任务的新一轮不继承上一轮停止中的按钮状态", async () => {
    const api = setup(base);
    render(<BackgroundTaskDetail {...props} />);
    fireEvent.click(await screen.findByRole("button", { name: "停止本次执行" }));
    await screen.findByText("停止请求已登记，正在等待执行事实更新。");
    api.replace({ ...base, id: "execution-2", run_id: "run-2" });
    fireEvent.click(screen.getByRole("button", { name: "刷新" }));
    await screen.findByText("运行 ID：run-2");
    await waitFor(() => expect(screen.getByRole("button", { name: "停止本次执行" })).toHaveProperty("disabled", false));
  });

  it("等待子运行按运行事实展示等待状态", async () => {
    setup({ ...base, child_run_ids: ["child-1"], run_state: { mode: { type: "suspended", reason: "delegation", control_id: "delegation-1", resume_stage: "calling_llm" }, iteration: 1, retry_count: 0, truncate_count: 0, loop_fingerprint: "" } });
    render(<BackgroundTaskDetail {...props} />);
    await screen.findByText("子运行：child-1");
    expect(screen.getByRole("heading", { name: /本次执行.*等待/ })).toBeTruthy();
  });

  it("已无驱动的可恢复运行不显示正在运行或提供续跑按钮", async () => {
    setup({ ...base, control_status: "recoverable" });
    render(<BackgroundTaskDetail {...props} />);
    expect(await screen.findByRole("heading", { name: "本次执行 · 执行已中断，等待处理" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: /恢复|续跑/ })).toBeNull();
  });
});
