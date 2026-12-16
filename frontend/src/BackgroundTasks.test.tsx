import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { BackgroundTasks } from "./BackgroundTasks";
import { TaskAttentions, WorkDetail } from "./WorkDetail";
import type { WorkGroup, WorkRecord } from "./types";

const at = "2030-01-02T08:00:00Z";
const refs = { source_ids: [], attention_ids: [], task_ids: [], links: [], unlinked: false };
const source: WorkGroup = { ...refs, group_kind: "source", id: "mail", title: "招聘进展", status: "active",
  source_ids: ["mail"], last_at: at, next_at: null, collection_count: 4, review_count: 1, run_count: 1,
  unchanged_count: 3, last_unchanged_at: at, error_code: null };
const review: WorkRecord = { ...refs, kind: "event_review", id: "c1", at, status: "applied", summary: "收到面试通知",
  error_code: null, run_id: "run-1", event_id: "e1", notification_id: 1, job_id: null, execution_id: null };
const props = { onWork: vi.fn(), onBack: vi.fn(), onFilter: vi.fn(), onSelect: vi.fn(), onOpenTask: vi.fn(),
  onOpenNavigation: vi.fn(), onOpenSourceSession: vi.fn() };
const page = (items: unknown[], next_cursor: string | null = null) => Response.json({ items, next_cursor });
afterEach(() => { vi.unstubAllGlobals(); vi.clearAllMocks(); });

it("同名工作按类别和 ID 区分，切换无关联委托时不接收前一筛选的迟到页", async () => {
  const user = userEvent.setup();
  let complete!: (response: Response) => void;
  const fetch = vi.fn(async (input: RequestInfo | URL) => {
    const params = new URL(String(input), "http://localhost").searchParams;
    if (params.get("cursor") === "more") return new Promise<Response>((resolve) => { complete = resolve; });
    if (params.get("type") === "delegation" && params.get("unlinked") === "true")
      return page([{ ...source, group_kind: "job", id: "j2", unlinked: true, title: "独立委托" }]);
    return page([source, { ...source, group_kind: "attention", id: "a1" }], "more");
  });
  vi.stubGlobal("fetch", fetch);
  render(<BackgroundTasks {...props} jobId={null} executionId={null} target={null} />);
  const messages = await screen.findAllByRole("button", { name: /招聘进展/ });
  expect(messages).toHaveLength(2);
  await user.click(messages[1]);
  expect(props.onWork).toHaveBeenCalledWith({ kind: "attention", id: "a1" });
  await user.click(screen.getByRole("button", { name: "加载更多" }));
  await user.click(screen.getByRole("checkbox", { name: "仅无关联委托" }));
  expect(await screen.findByText("独立委托")).toBeTruthy();
  await act(async () => complete(page([{ ...source, id: "obsolete", title: "过时页" }])));
  expect(screen.queryByText("过时页")).toBeNull();
  expect(screen.queryByText("招聘进展")).toBeNull();
});

it("来源历史保留零变化计数、判断与运行引用，采集页没有审批或执行控制", async () => {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/sources/mail")) return Response.json({ ...source, actions: ["stop"], interval: 600, version: 3 });
    if (url.includes("/work/source/mail/history?cursor=more")) return page([{ ...review, kind: "collection", id: "batch", summary: "无变化", run_id: null }]);
    if (url.includes("/work/source/mail/history?")) return page([review], "more");
    throw new Error(url);
  }));
  const user = userEvent.setup();
  render(<WorkDetail {...props} filter={{}} target={{ kind: "source", id: "mail" }} />);
  expect(await screen.findByText(/3 次没有变化/)).toBeTruthy();
  expect(screen.getByText("来源采集 · 进行中")).toBeTruthy();
  expect(await screen.findByText("run-1")).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "查看感知判断" }));
  expect(props.onWork).toHaveBeenCalledWith({ kind: "check", id: "c1" });
  await user.click(screen.getByRole("button", { name: "加载更早记录" }));
  expect(await screen.findByText("无变化")).toBeTruthy();
  expect(screen.getByText("run-1")).toBeTruthy();
  expect(screen.queryByRole("button", { name: /批准|停止本次执行/ })).toBeNull();
  await user.click(screen.getByRole("button", { name: "停止采集" }));
  expect(screen.getByText(/其他来源和关注会保留/)).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "取消" }));
});

it("只显示按来源命中的执行，区分整项与本轮关联", async () => {
  const links = [
    { scope: "job", job_id: "j1", execution_id: null, check_id: "c1", attention_id: null },
    { scope: "execution", job_id: "j1", execution_id: "second", check_id: null, attention_id: "a1" },
  ];
  const fetch = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/background/jobs/j1")) return Response.json({ job: { id: "j1", lifecycle: "active", title: "跟进" } });
    if (url.endsWith("/work/job/j1/history?source_id=mail")) {
      return page([{ ...review, kind: "delegation", job_id: "j1", id: "second", execution_id: "second", links }]);
    }
    throw new Error(url);
  });
  vi.stubGlobal("fetch", fetch);
  render(<WorkDetail {...props} filter={{ source_id: "mail", status: "active" }} target={{ kind: "job", id: "j1" }} />);
  expect(await screen.findByText("整项委托")).toBeTruthy();
  expect(screen.getByText("仅本轮")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "查看本轮执行" }));
  expect(props.onSelect).toHaveBeenCalledExactlyOnceWith("j1", "second");
});

it("多项关注只关闭明确选择的一项，结果未知时复用原请求 ID", async () => {
  const user = userEvent.setup();
  const posts: Array<{ url: string; request: { request_id: string; expected_version: number } }> = [];
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (init?.method === "POST") {
      posts.push({ url, request: JSON.parse(String(init.body)) });
      if (posts.length === 1) throw new Error("响应中断");
      return Response.json({ id: "a2", action: "close", status: "stopped", affected_ids: ["a2"] });
    }
    if (url.endsWith("/attentions?task_id=t1")) return page(["事务进度", "录用答复", "报销结果"].map((title, i) => ({
      ...source, id: "a" + (i + 1), group_kind: "attention", title, kind: i === 0 ? "task_progress" : "watch",
      actions: i === 0 ? [] : ["close"], task_id: "t1", version: i + 1,
    })));
    throw new Error(url);
  });
  vi.stubGlobal("fetch", fetch);
  render(<TaskAttentions taskId="t1" onWork={props.onWork} />);
  await user.click(screen.getByText("关联关注"));
  const target = (await screen.findByText("录用答复")).closest("section")!;
  expect(screen.getAllByRole("button", { name: "停止关注" })).toHaveLength(2);
  await user.click(within(target).getByRole("button", { name: "停止关注" }));
  expect(screen.getByText(/普通提醒不受影响/)).toBeTruthy();
  expect(posts).toHaveLength(0);
  await user.click(within(target).getByRole("button", { name: "确认停止关注" }));
  await user.click(await screen.findByRole("button", { name: "按原请求重试" }));
  await waitFor(() => expect(posts).toHaveLength(2));
  expect(posts[0]).toEqual({ url: "/api/v1/awareness/attentions/a2/close", request: { request_id: expect.any(String), expected_version: 2 } });
  expect(posts[1]).toEqual(posts[0]);
});

it("感知判断按原尝试号重试，返回新检查后按实际编号打开", async () => {
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input).endsWith("/checks/c1/retry") && init?.method === "POST")
      return Response.json({ id: "c1", action: "retry", status: "pending", affected_ids: ["c1", "c2"], new_check_id: "c2" });
    return Response.json({ ...review, status: "failed", actions: ["retry"], attempts: [], attempt: 3 });
  });
  vi.stubGlobal("fetch", fetch);
  render(<WorkDetail {...props} filter={{}} target={{ kind: "check", id: "c1" }} />);
  expect(await screen.findByRole("heading", { name: "感知判断 · 失败" })).toBeTruthy();
  expect(screen.getAllByText("判断详情")).toHaveLength(1);
  fireEvent.click(await screen.findByRole("button", { name: "重试判断" }));
  fireEvent.click(await screen.findByRole("button", { name: "查看新判断" }));
  expect(props.onWork).toHaveBeenCalledWith({ kind: "check", id: "c2" });
  const post = fetch.mock.calls.find(([, init]) => init?.method === "POST");
  expect(JSON.parse(String(post?.[1]?.body))).toEqual({ expected_attempt: 3, request_id: expect.any(String) });
});

it("从执行引用进入后台时先取真实归属，不根据其他委托推断", async () => {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (String(input).endsWith("/background/executions/round-2")) return Response.json({ id: "round-2", job_id: "real-job" });
    throw new Error(String(input));
  }));
  render(<BackgroundTasks {...props} jobId={null} executionId="round-2" target={null} />);
  await waitFor(() => expect(props.onSelect).toHaveBeenCalledExactlyOnceWith("real-job", "round-2"));
});

it("从委托筛选打开历史后返回时恢复原筛选", async () => {
  const user = userEvent.setup();
  const fetch = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/background/jobs/job")) return Response.json({ job: { id: "job", title: "简报", lifecycle: "active" } });
    if (url.includes("/work/job/job/history?")) return page([]);
    if (url.includes("/work?type=delegation")) return page([{ ...source, title: "简报", id: "job", group_kind: "job" }]);
    return page([source]);
  });
  vi.stubGlobal("fetch", fetch);
  const view = render(<BackgroundTasks {...props} jobId={null} executionId={null} target={null} />);
  await user.click(screen.getByRole("button", { name: "后台委托" }));
  await user.click(await screen.findByRole("button", { name: /简报/ }));
  expect(props.onWork).toHaveBeenCalledWith({ kind: "job", id: "job" });
  view.rerender(<BackgroundTasks {...props} jobId={null} executionId={null} target={{ kind: "job", id: "job" }} />);
  expect(await screen.findByText("执行与归属")).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "返回" }));
  expect(props.onBack).toHaveBeenCalledOnce();
  view.rerender(<BackgroundTasks {...props} jobId={null} executionId={null} target={null} />);
  expect(screen.getByRole("button", { name: "后台委托" }).getAttribute("aria-pressed")).toBe("true");
  expect(await screen.findByText("简报")).toBeTruthy();
});
