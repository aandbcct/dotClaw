import { act, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { NotificationCenter } from "./NotificationCenter";
import { useNotifications } from "./useNotifications";
import { localOperations } from "./operationsApi";
import { json, time } from "./test/operations";

afterEach(() => { vi.unstubAllGlobals(); vi.useRealTimers(); });

const alert = {
  kind: "operations", id: 3, title: "运行维护 · 持续故障", body: "一项持续关注的采集连接中断。",
  read_at: null, created_at: time, members: [], deliveries: [],
};
const props = {
  onOpenNavigation: vi.fn(), onOpenTask: vi.fn(), onOpenSummary: vi.fn(), onRefresh: vi.fn(async () => undefined),
  revision: 0, unreadCount: 1, connectionError: "", permission: "default" as const,
  permissionPending: false, permissionError: "", onEnableSystemNotifications: vi.fn(),
};

it("只在明确的普通网页回环地址尝试本机授权", () => {
  for (const hostname of ["127.0.0.1", "localhost", "[::1]"]) {
    expect(localOperations({ hostname, protocol: "http:" })).toBe(true);
    expect(localOperations({ hostname, protocol: "https:" })).toBe(true);
    expect(localOperations({ hostname, protocol: "file:" })).toBe(false);
  }
  for (const hostname of ["127.0.0.2", "0.0.0.0", "localhost.example", "192.168.1.1", "127.0.0.1.example"]) {
    expect(localOperations({ hostname, protocol: "https:" })).toBe(false);
  }
});

it("列表、单条和已读都带专用头，查看告警只打开故障，原通知更新可见，失权立即清除", async () => {
  let current = alert;
  let revoked = false;
  const open = vi.fn();
  const mock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.includes("/notifications?")) return json({
      items: revoked ? [] : [current], next_before_id: null, unread_count: 1, watermark: 3,
    });
    if (revoked) return json({ error: { code: "not_found", message: "记录不存在" } }, 404);
    if (url.endsWith("/notifications/3/read") && init?.method === "POST") return json({ ...current, read_at: time });
    if (url.endsWith("/notifications/3")) return json(current);
    throw new Error("未预期的请求");
  });
  vi.stubGlobal("fetch", mock);
  const { rerender } = render(<NotificationCenter {...props} onOpenIncident={open} />);
  fireEvent.click(await screen.findByRole("button", { name: /运行维护 · 持续故障/ }));
  await screen.findByText("已标记为已读");
  expect(screen.queryByRole("button", { name: /回复|重试|查看事务/ })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "查看故障详情" }));
  expect(open).toHaveBeenCalledWith(3);
  expect(mock).toHaveBeenCalledTimes(3);
  for (const [, init] of mock.mock.calls) expect(init?.headers).toEqual({ "X-DotClaw-Operations": "1" });
  current = { ...alert, title: "运行维护 · 已恢复" };
  rerender(<NotificationCenter {...props} revision={1} onOpenIncident={open} />);
  await screen.findByRole("heading", { name: "运行维护 · 已恢复" });
  revoked = true;
  rerender(<NotificationCenter {...props} revision={2} onOpenIncident={open} />);
  await waitFor(() => expect(screen.queryByRole("button", { name: "查看故障详情" })).toBeNull());
  expect(screen.queryByText(/运行维护 · 已恢复/)).toBeNull();
});

it("切换连接后迟到的通知详情不会继续调用标已读", async () => {
  let resolve!: (response: Response) => void;
  const mock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => String(input).includes("/notifications?")
    ? json({ items: [alert], unread_count: 1, next_before_id: null, watermark: 3 })
    : new Promise<Response>((done) => { resolve = done; }));
  vi.stubGlobal("fetch", mock);
  const { unmount } = render(<NotificationCenter {...props} onOpenIncident={vi.fn()} />);
  fireEvent.click(await screen.findByRole("button", { name: /运行维护 · 持续故障/ }));
  unmount();
  expect(mock.mock.calls[1][1]?.signal?.aborted).toBe(true);
  await act(async () => resolve(json(alert)));
  expect(mock).toHaveBeenCalledTimes(2);
});

it("增量遍历跨过站内告警，保留前后业务投递，告警不认领、不回复、不投递", async () => {
  vi.useFakeTimers();
  const deliver = vi.fn(async () => undefined);
  const delivery = { permission: () => "granted" as const, requestPermission: async () => "granted" as const, deliver };
  const mock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/capabilities")) return json({ system_channel: "browser", native_enabled: false, native_error: null });
    if (url.includes("/notifications?")) return json({ items: [], unread_count: 0, watermark: 1 });
    if (url.includes("/changes?")) return json({
      items: [{ ...alert, id: 2, kind: "reminder" }, alert, { ...alert, id: 4, kind: "reminder" }],
      next_after_id: 4, watermark: 4, unread_count: 3, has_more: false,
    });
    if (url.includes("-pending?")) return json({ items: [alert] });
    if (url.endsWith("/claim")) return json({ claim_id: "claim" });
    if (url.endsWith("/report")) return json({});
    throw new Error("未预期的请求");
  });
  vi.stubGlobal("fetch", mock);
  const { result } = renderHook(() => useNotifications(delivery, vi.fn()));
  await act(async () => { await vi.advanceTimersByTimeAsync(0); });
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(result.current.unreadCount).toBe(3);
  expect(deliver).toHaveBeenCalledTimes(2);
  expect(mock.mock.calls.filter(([url]) => String(url).includes("/notifications/3/"))).toHaveLength(0);
  const changes = mock.mock.calls.find(([url]) => String(url).includes("/changes?"));
  expect(changes?.[1]?.headers).toEqual({ "X-DotClaw-Operations": "1" });
  expect(mock.mock.calls.filter(([url]) => String(url).endsWith("/claim")).map(([url]) => url))
    .toEqual(["/api/v1/notifications/2/deliveries/claim", "/api/v1/notifications/4/deliveries/claim"]);
});
