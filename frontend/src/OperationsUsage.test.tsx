import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { OperationsWorkspace } from "./OperationsWorkspace";
import { timeRange } from "./OperationsShared";
import { attempt, json, maintenance, time, usage } from "./test/operations";

afterEach(() => { vi.unstubAllGlobals(); });
const show = (rootRunId?: string) => render(<OperationsWorkspace initialPage={{ kind: "usage", rootRunId }}
  onOpenTarget={vi.fn()} onOpenNavigation={vi.fn()} />);
const click = async (name: string) => fireEvent.click(await screen.findByRole("button", { name }));

it("分币种保留十进制金额与历史单价，分页只替换尝试并区分缺用量及缺价", async () => {
  const totals = { ...usage.totals, calls: 4, attempts: 6, usage_complete: 4, priced: 3, missing_usage: 2,
    missing_price: 2, unpriced: 3, amounts: { CNY: "0.0128", USD: "0.000000000000000123" } };
  const mock = maintenance(({ pathname, searchParams }) => {
    if (!pathname.endsWith("/usage")) return;
    const second = searchParams.get("cursor") === "next-opaque";
    return json({ ...usage, totals, next_cursor: second ? null : "next-opaque",
      attempts: second ? [
        { ...attempt, attempt_id: "failed", run_id: null, root_run_id: null, outcome: "interrupted", http_status: 429,
          missing_reason: "no_usage", unpriced_reason: "price_missing", amount: null, price_version: null,
          input_tokens: null, output_tokens: null, cached_input_tokens: null, unit_rates: null, usage_source: "unknown" },
        { ...attempt, attempt_id: "zero", run_id: null, root_run_id: null, amount: "0", input_tokens: 0,
          output_tokens: null, purpose: "embedding", embedding_kind: "knowledge_index", batch_index: 1, cached_input_tokens: null },
      ] : [attempt] });
  });
  show();
  const total = "CNY 0.0128 · USD 0.000000000000000123";
  await screen.findByText(total);
  expect(screen.getByText("逻辑请求 4 次 · 实际尝试 6 次")).toBeTruthy();
  expect(screen.getByText("用量完整 4/6 · 可计价 3/6")).toBeTruthy();
  expect(screen.getByText(/未计价 3 次 · 缺用量 2 次 · 缺单价 2 次/)).toBeTruthy();
  fireEvent.click(screen.getByText("local-provider · route-a · 成功"));
  expect(screen.getByText(/单价版本 v1.*输入 10 · 缓存 2 · 输出 30/)).toBeTruthy();
  expect(screen.getByText(/输入 1000（含缓存 400）.*输出 200/)).toBeTruthy();
  expect(screen.getByText(/请求模型 requested · 实际模型 route-a · 响应模型 response-a/)).toBeTruthy();
  await click("下一页");
  await screen.findByText(/独立调用 · 第 2 批/);
  expect(screen.getByText(total)).toBeTruthy();
  expect(screen.getByText(/未提供用量 · 无匹配价格/)).toBeTruthy();
  expect(screen.getByText(/输入 未知.*输出 未知/)).toBeTruthy();
  expect(screen.getByText("CNY 0")).toBeTruthy();
  expect(screen.getByText(/HTTP 429/)).toBeTruthy();
  expect(screen.queryByText(/欠费/)).toBeNull();
  expect(screen.queryByText(/attempt-one/)).toBeNull();
  await click("上一页");
  await screen.findByText(/attempt-one/);
  expect(mock.mock.calls.filter(([url]) => String(url).includes("cursor=next-opaque"))).toHaveLength(1);
});

it("从根运行逐层筛选用途、供应商、模型、单次运行和日期，明细可进入运行诊断", async () => {
  const requests: URLSearchParams[] = [];
  const keys: Record<string, string> = {
    purpose: "workbench", provider: "local-provider", model: "route-a", run_id: "child", date: "2026-12-27",
  };
  maintenance(({ pathname, searchParams }) => {
    if (!pathname.endsWith("/usage")) return;
    requests.push(searchParams);
    const key = keys[searchParams.get("group_by") || "purpose"];
    return json({ ...usage, groups: [{ ...usage.totals, key }] });
  });
  show("root");
  for (const text of ["工作台对话", "local-provider", "route-a", "child", "2026-12-27"]) await click("筛选" + text);
  await screen.findByText("按用途查看");
  expect(Object.fromEntries(requests[3])).toEqual({ root_run_id: "root", purpose: "workbench", provider: "local-provider", model: "route-a", group_by: "run_id" });
  expect(Object.fromEntries(requests.at(-1)!)).toEqual({
    purpose: "workbench", provider: "local-provider", model: "route-a", run_id: "child", group_by: "purpose",
    start: "2026-12-26T16:00:00.000Z", end: "2026-12-27T16:00:00.000Z",
  });
  fireEvent.click(screen.getByText("local-provider · route-a · 成功"));
  await click("查看运行 child");
  await screen.findByText("运行诊断 · 等待审批");
  await click("查看根运行用量");
  await screen.findByText("按用途查看");
  expect(Object.fromEntries(requests.at(-1)!)).toEqual({ root_run_id: "root" });
});

it("缺口、无计价与零出站不显示为零消费或无历史，互斥筛选在客户端拦截", async () => {
  const mock = maintenance(({ pathname, searchParams }) => {
    if (!pathname.endsWith("/usage")) return;
    const partial = !searchParams.has("model");
    return json({ ...usage, partial, attempts: [], gaps: partial ? [{ started_at: time, ended_at: null, reason_code: "unclean_shutdown" }] : [],
      totals: { ...usage.totals, calls: 3, attempts: 0, usage_complete: 0, priced: 0, amounts: {}, input_tokens: null, output_tokens: null } });
  });
  show();
  await screen.findByText(/记录缺口.*至 未知/);
  expect(screen.getByText("无法估算")).toBeTruthy();
  expect(screen.getByText("已知输入 未知 · 已知输出 未知 Token")).toBeTruthy();
  expect(screen.queryByText(/没有符合条件的记录/)).toBeNull();
  const root = screen.getByLabelText("根运行 ID");
  fireEvent.change(root, { target: { value: "root" } });
  fireEvent.change(screen.getByLabelText("单运行 ID"), { target: { value: "child" } });
  await click("查询用量");
  expect(screen.getByText("根运行 ID 和单运行 ID 只能选填一种。")).toBeTruthy();
  expect(mock).toHaveBeenCalledTimes(2);
  fireEvent.change(root, { target: { value: "" } });
  fireEvent.change(screen.getByLabelText("模型"), { target: { value: "A" } });
  await click("查询用量");
  await screen.findByText("有逻辑请求，没有实际出站尝试。");
  expect(screen.queryByText(/记录缺口/)).toBeNull();
});

it("弃用已失去可见性的运行筛选和迟到明细", async () => {
  let resolve!: (value: Response) => void;
  const mock = maintenance(({ pathname, searchParams }) => {
    if (!pathname.endsWith("/usage")) return;
    if (searchParams.has("model")) return new Promise<Response>((done) => { resolve = done; });
    if (searchParams.has("run_id")) return json({ error: "不该出现" }, 404);
    return json(usage);
  });
  show();
  await screen.findByText("实际尝试");
  fireEvent.change(screen.getByLabelText("模型"), { target: { value: "old" } });
  await click("查询用量");
  const signal = mock.mock.calls.at(-1)?.[1]?.signal;
  fireEvent.change(screen.getByLabelText("模型"), { target: { value: "" } });
  fireEvent.change(screen.getByLabelText("供应商"), { target: { value: "revoked-provider" } });
  fireEvent.change(screen.getByLabelText("单运行 ID"), { target: { value: "removed-source" } });
  await click("查询用量");
  await screen.findByText(/记录不存在或已不可见/);
  expect(signal?.aborted).toBe(true);
  await act(async () => resolve(json(usage)));
  expect(screen.queryByText(/attempt-one|不该出现|route-a/)).toBeNull();
  await waitFor(() => expect(screen.queryByDisplayValue("removed-source")).toBeNull());
  expect(screen.queryByDisplayValue("revoked-provider")).toBeNull();
});

it.each(["根运行 ID", "单运行 ID"])("撤权后分页锚点失效，清除%s、分组和关联信息且刷新不再重送", async (field) => {
  const reads: URLSearchParams[] = [];
  let healthReads = 0;
  // 接口默认每页 30 条，合计和分组始终覆盖全部匹配记录。
  const attempts = Array.from({ length: 30 }, (_, i) => ({
    ...attempt, call_id: `old-call-${i}`, attempt_id: `old-attempt-${i}`,
  }));
  const totals = { ...usage.totals, calls: 31, attempts: 31, usage_complete: 31, priced: 31,
    input_tokens: 31000, output_tokens: 6200, amounts: { CNY: "0.3968" } };
  maintenance(({ pathname, searchParams }) => {
    if (pathname.endsWith("/health")) healthReads++;
    if (!pathname.endsWith("/usage")) return;
    reads.push(searchParams);
    if (searchParams.has("cursor")) return json({ error: "不可回显的明细" }, 422);
    if (searchParams.get("group_by") === "run_id") return json({
      ...usage, attempts, totals, next_cursor: "revoked-anchor", groups: [{ ...totals, key: "child" }],
    });
    return json(usage);
  });
  show();
  await screen.findByText("实际尝试");
  for (const [label, value] of [[field, field === "根运行 ID" ? "root" : "child"], ["用途", "workbench"],
    ["供应商", "local-provider"], ["模型", "route-a"], ["分组", "run_id"],
    ["开始日期", "2026-12-26"], ["结束日期（含）", "2026-12-27"]]) {
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
  }
  await click("查询用量");
  await screen.findByText("按运行查看");
  expect(screen.getByText(/逻辑请求 31 次 · 实际尝试 31 次/)).toBeTruthy();
  expect(screen.getByText(/尝试编号 old-attempt-29/)).toBeTruthy();
  await click("下一页");
  await screen.findByText(/筛选条件或分页已失效/);
  expect(reads.at(-1)?.get("cursor")).toBe("revoked-anchor");
  expect(reads.at(-1)?.get(field === "根运行 ID" ? "root_run_id" : "run_id")).toBe(field === "根运行 ID" ? "root" : "child");
  expect(document.body.textContent).not.toMatch(/child|root|route-a|local-provider|old-attempt|old-call|0\.3968|31 次|不可回显的明细/);
  for (const name of ["根运行 ID", "单运行 ID", "用途", "模型", "供应商", "开始日期", "结束日期（含）"]) {
    expect((screen.getByLabelText(name) as HTMLInputElement).value).toBe("");
  }
  expect((screen.getByLabelText("分组") as HTMLSelectElement).value).toBe("purpose");
  expect(screen.queryByRole("navigation", { name: "分页" })).toBeNull();
  await click("刷新维护状态");
  await waitFor(() => expect(healthReads).toBe(2));
  expect(reads).toHaveLength(3);
  await click("查询用量");
  await screen.findByText("实际尝试");
  expect(Object.fromEntries(reads.at(-1)!)).toEqual({ group_by: "purpose" });
});

it("首屏筛选参数错误保留输入，便于修正", async () => {
  maintenance(({ pathname, searchParams }) => {
    if (pathname.endsWith("/usage") && searchParams.has("model")) return json({}, 422);
  });
  show("root");
  await screen.findByText("实际尝试");
  fireEvent.change(screen.getByLabelText("模型"), { target: { value: "待修正" } });
  await click("查询用量");
  await screen.findByText(/筛选条件或分页已失效/);
  expect(screen.getByDisplayValue("待修正")).toBeTruthy();
  expect(screen.getByDisplayValue("root")).toBeTruthy();
});

it("跨夏令时的结束日按当地次日零点排除，起止颠倒时拒绝", () => {
  expect(Object.fromEntries(timeRange("2026-03-08", "2026-03-08", "America/New_York")))
    .toEqual({ start: "2026-03-08T05:00:00.000Z", end: "2026-03-09T04:00:00.000Z" });
  expect(() => timeRange("2026-12-27", "2026-12-26", "UTC")).toThrow("开始日期不能晚于结束日期。");
});
