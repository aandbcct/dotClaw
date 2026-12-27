import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { BackgroundTaskDetail } from "./BackgroundTaskDetail";
import { BackgroundExecutionDialog } from "./BackgroundExecutionControls";
import { OpenRunDiagnostic } from "./OperationsLink";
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

function setup(initial: BackgroundExecution, control?: (body: Record<string, unknown>) => Response) {
  let execution = initial;
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (init?.method === "POST" && control) return control(JSON.parse(String(init.body)));
    if (url.endsWith("/cancel")) return json({ execution_id: execution.id, run_id: execution.run_id, status: "requested" });
    if (url.endsWith("/stop")) return json({ ...job, lifecycle: "stopped", version: 2 });
    if (url.includes("/executions?")) return json({ items: execution.job_id === job.id ? [{ ...execution, controls: [] }] : [], next_before_id: null });
    if (url.includes("/background/executions/")) return json(execution);
    if (url.endsWith(`/jobs/${job.id}`)) return json({ job, latest_execution: { id: execution.id, state: execution.state, outcome: execution.outcome, created_at: timestamp }, task_title: null });
    throw new Error(`未预期的请求：${init?.method || "GET"} ${url}`);
  });
  vi.stubGlobal("fetch", fetch);
  return { fetch, replace: (next: BackgroundExecution) => { execution = next; } };
}

describe("后台执行详情契约", () => {
  it("从执行详情定位本次运行，查看诊断不触发控制操作", async () => {
    const api = setup({ ...base, state: "settled", outcome: "failed" });
    const open = vi.fn();
    render(<OpenRunDiagnostic.Provider value={open}><BackgroundTaskDetail {...props} /></OpenRunDiagnostic.Provider>);
    fireEvent.click(await screen.findByRole("button", { name: "查看运行诊断" }));
    expect(open).toHaveBeenCalledWith("run-1");
    expect(api.fetch.mock.calls.every(([, init]) => (init?.method ?? "GET") === "GET")).toBe(true);
  });

  const approval = { action: "approval" as const, run_id: "child", approval_id: "a/1", call_id: "c", target_version: "v1", summary: "替换原稿", target_path: "draft.txt", preview: "完整的拟写文本", expires_at: null };

  it.each([["/jobs/job-1", 401], ["/executions?", 403], ["/executions/execution-1", 404]] as const)("已打开的委托或执行失去访问权后移除旧内容和控制按钮 %s", async (endpoint, status) => {
    const api = setup({ ...base, controls: [approval] });
    render(<BackgroundTaskDetail {...props} />);
    await screen.findByText("完整的拟写文本");
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => String(url).includes(endpoint)
      ? Promise.resolve(Response.json({ error: { message: "已不可访问", code: "denied" } }, { status }))
      : api.fetch(url, init));
    fireEvent.focus(window);
    await screen.findByText("已不可访问");
    expect(screen.queryByText("完整的拟写文本")).toBeNull();
    expect(screen.queryByText("汇总资料")).toBeNull();
    expect(screen.getByRole("button", { name: "返回后台任务" })).toBeTruthy();
    vi.stubGlobal("fetch", api.fetch);
    fireEvent.click(screen.getByRole("button", { name: "重试" }));
    await screen.findByText("完整的拟写文本");
  });

  it("选中执行的历史状态与详情中的子任务审批一致", async () => {
    setup({ ...base, run_state: { mode: { type: "suspended", reason: "delegation" } }, controls: [approval] });
    render(<BackgroundTaskDetail {...props} />);
    await screen.findByRole("heading", { name: "本次执行 · 等待审批" });
    expect(screen.getByRole("button", { name: /等待审批/ }).getAttribute("aria-current")).toBe("true");
  });

  it("后台网页审批缺少操作详情时只能拒绝", async () => {
    setup({ ...base, controls: [{ ...approval, summary: "读取网页", target_path: null, preview: null }] });
    render(<BackgroundTaskDetail {...props} />);
    expect(await screen.findByText(/缺少操作详情/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "批准本次" })).toHaveProperty("disabled", true);
    expect(screen.getByRole("button", { name: "拒绝" })).toHaveProperty("disabled", false);
  });

  it.each([true, false])("仅详情读取预览，审批只提交本人决定和原版本 %s", async (approved) => {
    const api = setup({ ...base, controls: [approval] }, (body) => json({ request_id: body.request_id, execution_id: base.id, status: "pending", reason: null }));
    render(<BackgroundTaskDetail {...props} />);
    expect(await screen.findByText("完整的拟写文本")).toBeTruthy();
    expect(screen.getByText("目标文件：draft.txt")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "继续执行" })).toBeNull();
    expect(api.fetch.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: approved ? "批准本次" : "拒绝" }));
    await screen.findByText("控制请求已受理，等待处理");
    const posts = api.fetch.mock.calls.filter(([, init]) => init?.method === "POST");
    expect(posts).toHaveLength(1);
    expect(posts[0][0]).toBe("/api/v1/background/executions/execution-1/approvals/a%2F1");
    expect(JSON.parse(String(posts[0][1]?.body))).toEqual({ request_id: expect.any(String), approved, target_version: "v1" });
    expect(screen.getByRole("button", { name: "批准本次" })).toHaveProperty("disabled", true);
  });

  it("助理按执行 ID 重读，旧卡冲突后只展示新目标，不发送对话或自动重试", async () => {
    const api = setup({ ...base, controls: [approval] }, () => new Response(JSON.stringify({ error: { code: "version_conflict", message: "原稿变化" } }), { status: 409 }));
    render(<BackgroundExecutionDialog executionId={base.id} onClose={vi.fn()} />);
    await screen.findByText("完整的拟写文本");
    api.replace({ ...base, controls: [{ ...approval, approval_id: "new", target_version: "v2", preview: "重新审阅" }] });
    fireEvent.click(screen.getByRole("button", { name: "批准本次" }));
    await screen.findByText("重新审阅");
    expect(screen.getByRole("alert").textContent).toContain("原稿变化");
    expect(screen.queryByText("完整的拟写文本")).toBeNull();
    expect(api.fetch.mock.calls.map(([url]) => String(url))).toEqual([
      "/api/v1/background/executions/execution-1",
      "/api/v1/background/executions/execution-1/approvals/a%2F1",
      "/api/v1/background/executions/execution-1",
    ]);
  });

  it("仅安全继续卡允许申请继续，原控制请求失效原因可见", async () => {
    const api = setup({ ...base, controls: [{ action: "resume", run_id: "child", target_version: "checkpoint", expires_at: null, summary: "安全继续" }],
      last_control: { request_id: "old", execution_id: base.id, status: "stale", reason: "版本变化" } },
      (body) => json({ request_id: body.request_id, execution_id: base.id, status: "pending", reason: null }));
    render(<BackgroundTaskDetail {...props} />);
    await screen.findByText(/控制请求已失效.*版本变化/);
    fireEvent.click(screen.getByRole("button", { name: "继续执行" }));
    const post = api.fetch.mock.calls.find(([url]) => String(url).endsWith("/resume"));
    expect(JSON.parse(String(post?.[1]?.body))).toEqual({ request_id: expect.any(String), target_version: "checkpoint" });
    expect(screen.queryByRole("button", { name: "批准本次" })).toBeNull();
  });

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

it("直接打开旧执行时按轮次查询关联，审批仍由真实执行提供", async () => {
  const fetch = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/awareness/work/job/job-1/history?execution_id=execution-1")) return json({
      items: [{ ...base, execution_id: base.id, task_ids: [], source_ids: [], attention_ids: [], unlinked: false,
        links: [{ scope: "execution", execution_id: base.id, job_id: job.id, check_id: "check-1" }] }], next_cursor: null,
    });
    if (url.includes("/executions?")) return json({ items: [base], next_before_id: null });
    if (url.includes("/background/executions/")) return json({ ...base, controls: [] });
    if (url.endsWith("/jobs/job-1")) return json({ job, latest_execution: base, task_title: null });
    throw new Error(url);
  });
  vi.stubGlobal("fetch", fetch);
  const onWork = vi.fn();
  render(<BackgroundTaskDetail {...props} executionId={base.id} onWork={onWork} />);
  fireEvent.click(await screen.findByRole("button", { name: "关联判断" }));
  expect(onWork).toHaveBeenCalledWith({ kind: "check", id: "check-1" });
  expect(screen.queryByRole("button", { name: "批准本次" })).toBeNull();
});
