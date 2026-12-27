import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { OperationsWorkspace } from "./OperationsWorkspace";
import { health, json, maintenance, run, time } from "./test/operations";

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });
const props = { onOpenTarget: vi.fn(), onOpenNavigation: vi.fn() };
const initialPage = { kind: "runs" as const, runId: "child" };
const preview = () => fireEvent.click(screen.getByRole("button", { name: "预览诊断摘要" }));
const save = () => fireEvent.click(screen.getByRole("button", { name: "保存到本机" }));

function files() {
  const create = vi.fn((_file: Blob) => "blob:as-test");
  const revoke = vi.fn();
  const urls = URL;
  vi.stubGlobal("URL", class extends urls {
    static createObjectURL = create;
    static revokeObjectURL = revoke;
  });
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
  return { create, revoke, click };
}

it("运行列表按日期、用途、错误码和游标只读查询，返回时保留筛选", async () => {
  const queries: URLSearchParams[] = [];
  const mock = maintenance(({ pathname, searchParams }) => {
    if (!pathname.endsWith("/runs")) return;
    queries.push(searchParams);
    const older = searchParams.has("cursor");
    return json({ items: [{ ...run, state: older ? "waiting_delegation" : "waiting_recovery" }],
      next_cursor: older ? null : "opaque+next", partial: true });
  });
  render(<OperationsWorkspace {...props} initialPage={{ kind: "runs" }} />);
  await screen.findByText(/工作台对话 · 等待恢复/);
  fireEvent.change(screen.getByLabelText("用途"), { target: { value: "assistant" } });
  fireEvent.change(screen.getByLabelText("开始日期"), { target: { value: "2026-12-22" } });
  fireEvent.change(screen.getByLabelText("结束日期（含）"), { target: { value: "2026-12-23" } });
  fireEvent.change(screen.getByLabelText("错误码"), { target: { value: "rate_limit" } });
  fireEvent.change(screen.getByLabelText("模型"), { target: { value: "frozen / one" } });
  fireEvent.click(screen.getByRole("button", { name: "查询运行" }));
  fireEvent.click(await screen.findByRole("button", { name: "下一页" }));
  fireEvent.click(await screen.findByRole("button", { name: /工作台对话 · 等待子任务/ }));
  await screen.findByText("运行诊断 · 等待审批");
  fireEvent.click(screen.getByRole("button", { name: /返回运行列表/ }));
  await screen.findByText(/工作台对话 · 等待子任务/);
  expect(Object.fromEntries(queries.at(-1)!)).toEqual({
    purpose: "assistant", error_code: "rate_limit", model: "frozen / one", cursor: "opaque+next",
    start: "2026-12-21T16:00:00.000Z", end: "2026-12-23T16:00:00.000Z",
  });
  expect(mock.mock.calls.every(([, init]) => !init?.method || init.method === "GET")).toBe(true);
});

it("提交意图覆盖已结束状态，展示最后成功和失败证据，旧零值不加入实际尝试", async () => {
  const mock = maintenance(({ pathname }) => {
    if (pathname.endsWith("/runs/child")) return json({ ...run, committing: true, state: "completed",
      partial: true, issues: ["tool_effect_unknown", "missing_event_pair"], log_evidence: ["log_partial"],
      attempts: [], related_runs: ["parent"], steps: [
        { sequence: 1, kind: "llm", state: "completed", duration_ms: 0, evidence: "trace" },
        { sequence: 2, kind: "tool", state: "failed", reason_code: "unknown_effect", evidence: "trace" },
      ], legacy: [{ sequence: 8, occurred_at: time, input_tokens: 0, output_tokens: null, usage_complete: true }],
    });
    if (pathname.endsWith("/runs/parent")) return json({ ...run, run_id: "parent", state: "cancelling" });
  });
  render(<OperationsWorkspace {...props} initialPage={initialPage} />);
  await screen.findByText("运行诊断 · 正在提交");
  expect(screen.getByText(/工具效果未知，请先核对外部结果/)).toBeTruthy();
  expect(screen.getByText("最后成功步骤 · 1 模型调用")).toBeTruthy();
  expect(screen.getByText("失败位置 · 2 工具执行")).toBeTruthy();
  expect(screen.getByText(/0 毫秒/)).toBeTruthy();
  expect(screen.getByText(/旧事件中的零值不能确认为真实零/)).toBeTruthy();
  expect(screen.getByText(/事件 8.*输入 0 · 输出 未知/)).toBeTruthy();
  expect(screen.queryByText("实际尝试")).toBeNull();
  expect(screen.queryByRole("button", { name: /重试|批准|恢复运行|放弃/ })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "parent" }));
  await screen.findByText("运行诊断 · 正在取消");
  expect(screen.queryByText("历史报告值")).toBeNull();
  expect(mock.mock.calls).toHaveLength(3);
});

it("预览、取消不落盘，语义相同但字节不同必须重新预览，下载只保存新响应", async () => {
  const { click, create, revoke } = files();
  const first = '{"format":1,"run":1}';
  const changed = '{ "format":1,"run":1}';
  const replies = [first, first, changed, changed, changed];
  const mock = maintenance(({ pathname }) => pathname.endsWith("/diagnostic")
    ? new Response(replies.shift(), { headers: { "Content-Type": "application/json" } }) : undefined);
  render(<OperationsWorkspace {...props} initialPage={initialPage} />);
  await screen.findByText("运行诊断 · 等待审批");
  preview();
  expect((await screen.findByLabelText("诊断预览")).textContent).toBe(first);
  fireEvent.click(screen.getByRole("button", { name: "取消预览" }));
  expect(screen.queryByLabelText("诊断预览")).toBeNull();
  expect(create).not.toHaveBeenCalled();
  preview();
  await screen.findByLabelText("诊断预览");
  save();
  await screen.findByText(/诊断内容已变化/);
  expect(screen.queryByLabelText("诊断预览")).toBeNull();
  expect(create).not.toHaveBeenCalled();
  preview();
  expect((await screen.findByLabelText("诊断预览")).textContent).toBe(changed);
  save();
  await waitFor(() => expect(click).toHaveBeenCalledOnce());
  expect(create).toHaveBeenCalledOnce();
  const file = create.mock.calls[0][0];
  expect(file.type).toBe("application/json");
  expect(file.size).toBe(changed.length);
  expect((click.mock.contexts[0] as HTMLAnchorElement).download).toBe("dotclaw-diagnostic.json");
  expect(revoke).toHaveBeenCalledWith("blob:as-test");
  expect(screen.queryByLabelText("诊断预览")).toBeNull();
  expect(mock.mock.calls.filter(([url]) => String(url).endsWith("/diagnostic"))).toHaveLength(5);
  expect(mock.mock.calls.every(([, init]) => (init?.method ?? "GET") === "GET" && !init?.body)).toBe(true);
});

it("诊断接口误返附加字段时拒绝整份预览，不在页面或文件中泄露原始数据", async () => {
  const { create } = files();
  maintenance(({ pathname }) => pathname.endsWith("/diagnostic") ? json({
    format: 1, run: 1, steps: [{ number: 1, kind: "tool", state: "completed", result: "private-marker" }],
  }) : undefined);
  render(<OperationsWorkspace {...props} initialPage={initialPage} />);
  await screen.findByText("运行诊断 · 等待审批");
  preview();
  await screen.findByText(/诊断摘要未能读取或保存/);
  expect(screen.queryByText(/private-marker/)).toBeNull();
  expect(screen.queryByLabelText("诊断预览")).toBeNull();
  expect(create).not.toHaveBeenCalled();
});

it.each([403, 404])("下载前重新鉴权失败 %i 时清除旧摘要、运行和关联项", async (status) => {
  const { create } = files();
  let read = false;
  maintenance(({ pathname }) => {
    if (pathname.endsWith("/runs/child")) return json({ ...run, related_runs: ["sensitive-relation"] });
    if (pathname.endsWith("/diagnostic")) {
      if (read) return json({ error: "内部错误原文" }, status);
      read = true;
      return json({ format: 1, run: 1 });
    }
  });
  render(<OperationsWorkspace {...props} initialPage={initialPage} />);
  await screen.findByText("sensitive-relation");
  preview();
  await screen.findByLabelText("诊断预览");
  save();
  await screen.findByText(status === 404 ? /记录不存在或已不可见/ : /仅限已授权的本机/);
  expect(screen.queryByText(/sensitive-relation|route-a|child|内部错误原文/)).toBeNull();
  expect(screen.queryByLabelText("诊断预览")).toBeNull();
  expect(create).not.toHaveBeenCalled();
});

it("切换连接时取消保存，忽略不遵守中止信号的旧响应", async () => {
  const { create } = files();
  let resolve!: (response: Response) => void;
  let calls = 0;
  const payload = { format: 1, run: 1 };
  const mock = maintenance(({ pathname }) => {
    if (pathname.endsWith("/diagnostic")) return calls++ === 0 ? json(payload)
      : new Promise<Response>((done) => { resolve = done; });
  });
  const { rerender } = render(<OperationsWorkspace {...props} connectionKey="a" initialPage={initialPage} />);
  await screen.findByText("运行诊断 · 等待审批");
  preview();
  await screen.findByLabelText("诊断预览");
  save();
  const signal = mock.mock.calls.at(-1)?.[1]?.signal;
  rerender(<OperationsWorkspace {...props} connectionKey="b" />);
  expect(signal?.aborted).toBe(true);
  expect(screen.queryByLabelText("诊断预览")).toBeNull();
  await act(async () => resolve(json(payload)));
  expect(create).not.toHaveBeenCalled();
  expect(screen.queryByText("运行诊断 · 等待审批")).toBeNull();
  expect(await screen.findByText("健康检查")).toBeTruthy();
});

it("宿主代次变化时不带旧运行号重查", async () => {
  let generation = "one";
  const mock = maintenance(({ pathname }) => pathname.endsWith("/health") ? json({ ...health, generation }) : undefined);
  render(<OperationsWorkspace {...props} initialPage={initialPage} />);
  await screen.findByText("运行诊断 · 等待审批");
  generation = "two";
  fireEvent.click(screen.getByRole("button", { name: "刷新维护状态" }));
  await screen.findByText("健康检查");
  expect(mock.mock.calls.filter(([url]) => String(url).includes("/runs/"))).toHaveLength(1);
});
