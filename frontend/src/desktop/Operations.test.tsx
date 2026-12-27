import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeAll, expect, it, vi } from "vitest";
import { App } from "../App";
import { getNotificationChanges } from "../api";
import { OperationsWorkspace } from "../OperationsWorkspace";
import { json, time } from "../test/operations";
import { desktopFixture } from "../test/operationsDesktop";
import { bindDesktop } from "./transport";

const invoke = vi.hoisted(() => vi.fn());
vi.mock("@tauri-apps/api/core", () => ({ invoke, isTauri: () => true }));
beforeAll(() => bindDesktop({ port: 31415, scope: "local", token: "test-local" }));
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); invoke.mockReset(); sessionStorage.clear(); localStorage.clear(); });

const payload = '{ "format":1, "run":1, "steps":[] }';
const diagnostic = () => new Response(payload, { headers: { "Content-Type": "application/json" } });
const click = async (name: string | RegExp) => fireEvent.click(await screen.findByRole("button", { name }));
const preview = async () => { await click("预览诊断摘要"); await screen.findByLabelText("诊断预览"); };

it("本机导航接入维护页，备份识别媒体库和桌面参数，复核一致后才原样交给系统保存", async () => {
  const { desktop, fetcher } = desktopFixture("local", (path) => {
    if (path === "/operations/backup-status") return json({
      categories: ["business", "assistant_media"], omissions: ["credentials"], last_verified_backup: null, partial: false,
    });
    if (path.endsWith("/diagnostic")) return diagnostic();
  });
  const download = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
  render(<App desktop={desktop} />);
  await click("运行维护");
  await screen.findByText("健康检查");
  await click("备份与恢复");
  expect(await screen.findByText("个人事务库、助理媒体库")).toBeTruthy();
  expect(screen.getByText(/--config "<资源目录\/config.example.yaml>" --desktop-root "<桌面数据目录>" doctor/)).toBeTruthy();
  await click("运行诊断");
  await click(/工作台对话 · 等待审批/);
  await preview();
  expect(invoke).not.toHaveBeenCalled();
  await click("保存到本机");
  await waitFor(() => expect(invoke).toHaveBeenCalledOnce());
  const [command, bytes, options] = invoke.mock.calls[0];
  expect(command).toBe("save_file");
  expect(Array.from(bytes)).toEqual(Array.from(new TextEncoder().encode(payload)));
  expect(options).toEqual({ headers: { "x-filename": "dotclaw-diagnostic.json" } });
  expect(download).not.toHaveBeenCalled();
  expect(screen.queryByLabelText("诊断预览")).toBeNull();
  const reads = fetcher.mock.calls.filter(([url]) => String(url).includes("/operations/"));
  expect(reads.filter(([url]) => String(url).endsWith("/diagnostic"))).toHaveLength(2);
  for (const [url, init] of reads) {
    expect(String(url).startsWith("http://127.0.0.1:31415/api/v1/operations/")).toBe(true);
    expect(new Headers(init?.headers).get("Authorization")).toBe("Bearer test-local");
    expect(new Headers(init?.headers).has("X-DotClaw-Operations")).toBe(false);
    expect(init?.mode).not.toBe("same-origin");
    expect(init?.method ?? "GET").toBe("GET");
    expect(init?.cache).toBe("no-store");
    expect(init?.credentials).toBe("omit");
  }
});

it("切换桌面标签立即销毁预览，中止未完成保存，迟到响应不能落盘", async () => {
  let finish!: (reply: Response) => void;
  let reads = 0;
  const { desktop, fetcher } = desktopFixture("local", (path) => {
    if (path.endsWith("/diagnostic")) return ++reads === 1 ? diagnostic()
      : new Promise<Response>((resolve) => { finish = resolve; });
  });
  render(<App desktop={desktop} />);
  await click("运行维护");
  await click("运行诊断");
  await click(/工作台对话 · 等待审批/);
  await preview();
  await click("保存到本机");
  const signal = fetcher.mock.calls.filter(([url]) => String(url).endsWith("/diagnostic")).at(-1)?.[1]?.signal;
  fireEvent.keyDown(window, { key: "Tab", ctrlKey: true });
  expect(signal?.aborted).toBe(true);
  expect(screen.queryByLabelText("诊断预览")).toBeNull();
  await act(async () => finish(diagnostic()));
  fireEvent.keyDown(window, { key: "Tab", ctrlKey: true });
  await screen.findByText("健康检查");
  expect(screen.queryByLabelText("诊断预览")).toBeNull();
  expect(invoke).not.toHaveBeenCalled();
});

it("切换连接中止未完成的本机预览，外部工作区忽略迟到响应", async () => {
  let finish!: (reply: Response) => void;
  const { desktop, fetcher } = desktopFixture("local", (path) => {
    if (path.endsWith("/diagnostic")) return new Promise<Response>((resolve) => { finish = resolve; });
  });
  const view = render(<App desktop={desktop} connectionKey="local-1" />);
  await click("运行维护");
  await click("运行诊断");
  await click(/工作台对话 · 等待审批/);
  await click("预览诊断摘要");
  const signal = fetcher.mock.calls.find(([url]) => String(url).endsWith("/diagnostic"))?.[1]?.signal;
  const remote = desktopFixture("external", () => undefined);
  view.rerender(<App desktop={remote.desktop} connectionKey="external-2" />);
  expect(signal?.aborted).toBe(true);
  await act(async () => finish(diagnostic()));
  expect(screen.queryByLabelText("诊断预览")).toBeNull();
  expect(screen.queryByRole("button", { name: /运行维护/ })).toBeNull();
  expect(remote.fetcher.mock.calls.some(([url]) => String(url).includes("/operations/"))).toBe(false);
  expect(invoke).not.toHaveBeenCalled();
});

it("摘要变化要求重新预览，系统保存失败时清空内容且不退回网页下载", async () => {
  let reads = 0;
  desktopFixture("local", (path) => {
    if (path.endsWith("/diagnostic")) return ++reads === 1 ? diagnostic() : json(JSON.parse(payload));
  });
  const download = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
  render(<OperationsWorkspace initialPage={{ kind: "runs", runId: "child" }} onOpenTarget={vi.fn()} onOpenNavigation={vi.fn()} />);
  await preview();
  await click("保存到本机");
  await screen.findByText(/诊断内容已变化/);
  expect(screen.queryByLabelText("诊断预览")).toBeNull();
  expect(invoke).not.toHaveBeenCalled();
  invoke.mockRejectedValueOnce(new Error("不可展示的文件路径"));
  await preview();
  await click("保存到本机");
  await screen.findByText(/诊断摘要未能读取或保存/);
  expect(screen.queryByText("不可展示的文件路径")).toBeNull();
  expect(screen.queryByLabelText("诊断预览")).toBeNull();
  expect(invoke).toHaveBeenCalledOnce();
  expect(download).not.toHaveBeenCalled();
});

it.each([401, 403, 404])("本机诊断二次请求失权 %i 不留原标识或预览", async (status) => {
  let reads = 0;
  desktopFixture("local", (path) => {
    if (path.endsWith("/diagnostic")) return ++reads === 1 ? diagnostic() : json({ message: "机密原文" }, status);
  });
  render(<OperationsWorkspace initialPage={{ kind: "runs", runId: "child" }} onOpenTarget={vi.fn()} onOpenNavigation={vi.fn()} />);
  await preview();
  await click("保存到本机");
  await screen.findByText(status === 404 ? /记录不存在或已不可见/ : /仅限已授权的本机/);
  expect(screen.queryByText(/child|机密原文|route-a/)).toBeNull();
  expect(screen.queryByLabelText("诊断预览")).toBeNull();
  expect(invoke).not.toHaveBeenCalled();
});

it("站内告警使用桌面连接查看、标读和下钻，四种通知请求均不带网页专用头", async () => {
  const item = { id: 81, kind: "operations", title: "运行维护 · 关注中断", body: "采集中断", created_at: time,
    read_at: null, members: [], deliveries: [] };
  let allowed = true;
  const { desktop, fetcher } = desktopFixture("local", (path) => {
    if (path === "/notifications") return json({ items: allowed ? [item] : [], unread_count: 0, next_before_id: null, watermark: 81 });
    if (path === "/notifications/81") return allowed ? json(item) : json({ error: { message: "已失权" } }, 404);
    if (path === "/notifications/81/read") return json({ ...item, read_at: time });
    if (path === "/operations/incidents/81") return json({ component: "source", impact: "采集中断", affected: [],
      reason_code: "connection_interrupted", state: "stopped", first_seen_at: time, opened_at: time, last_seen_at: time });
  });
  render(<App desktop={desktop} />);
  await click("通知");
  await click(/运行维护 · 关注中断/);
  await screen.findByText("已标记为已读");
  await click("查看故障详情");
  await screen.findByText("来源采集 · 已停止关注");
  await getNotificationChanges(81);
  const calls = fetcher.mock.calls.filter(([url]) => String(url).includes("/notifications"));
  expect(calls.some(([url]) => String(url).endsWith("/81/read"))).toBe(true);
  expect(calls.some(([url]) => String(url).includes("/changes?after_id=81"))).toBe(true);
  for (const [url, init] of calls) {
    expect(new Headers(init?.headers).get("Authorization")).toBe("Bearer test-local");
    expect(new Headers(init?.headers).has("X-DotClaw-Operations")).toBe(false);
    expect(String(url)).not.toContain("deliveries");
  }
  allowed = false;
  await click("通知");
  await waitFor(() => expect(screen.queryByText("查看故障详情")).toBeNull());
  expect(screen.queryByText(/运行维护 · 关注中断/)).toBeNull();
  expect(invoke).not.toHaveBeenCalled();
});
