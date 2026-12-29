import { act, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useNotifications } from "./useNotifications";
import type { NotificationDeliveryPort } from "./notificationDelivery";

afterEach(() => { vi.unstubAllGlobals(); vi.useRealTimers(); });

const item = {
  id: 2,
  kind: "reminder",
  occurrence_id: "occ-2",
  created_at: "2026-11-20T01:00:00Z",
  read_at: null,
  title: "准备评审",
  body: "提醒时间：2026-11-20T01:00:00Z",
  members: [{ task_id: "task-1", title_snapshot: "准备评审", missed: false, overdue: false, current_status: "pending", current_is_overdue: false }],
  deliveries: [],
};
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

function Harness({ delivery }: { delivery: NotificationDeliveryPort }) {
  const state = useNotifications(delivery, () => undefined);
  return <div data-revision={state.revision}><span>{state.unreadCount}</span><p role="alert">{state.connectionError}</p></div>;
}

async function settlePromises() {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();
  });
}

describe("全局通知轮询", () => {
  it("读取通知能力单独失败时保留错误，并在下一轮恢复 Windows 状态", async () => {
    vi.useFakeTimers();
    let attempts = 0;
    vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
      if (String(input).endsWith("/notifications/capabilities")) {
        if (++attempts === 1) return json({ error: { message: "暂时无法读取系统通知", code: "offline" } }, 503);
        return json({ system_channel: "windows", native_enabled: true, native_error: null });
      }
      return json({ items: [], unread_count: 1, watermark: 1, next_after_id: 1, has_more: false });
    });
    const delivery: NotificationDeliveryPort = { permission: () => "default", requestPermission: async () => "default", deliver: vi.fn() };
    render(<Harness delivery={delivery} />);
    await settlePromises();
    expect(screen.getByRole("alert").textContent).toBe("暂时无法读取系统通知");
    await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
    expect(attempts).toBe(2);
    expect(screen.getByRole("alert").textContent).toBe("");
  });
  it("同一后台通知更新水位而无新 ID 时刷新站内列表，不重新投递", async () => {
    vi.useFakeTimers();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/notifications/capabilities")) return json({ system_channel: "browser", native_enabled: false, native_error: null });
      if (url.includes("/notifications?")) return json({ items: [], unread_count: 0, watermark: 1 });
      if (url.includes("/notifications/changes?")) return json({ items: [], unread_count: 1, watermark: 2, next_after_id: 2, has_more: false });
      throw new Error(url);
    }));
    const delivery: NotificationDeliveryPort = { permission: () => "default", requestPermission: async () => "default", deliver: vi.fn() };
    render(<Harness delivery={delivery} />);
    await settlePromises();
    await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
    expect(screen.getByText("1").parentElement?.dataset.revision).toBe("1");
    expect(delivery.deliver).not.toHaveBeenCalled();
  });

  it("投递失败时回报 failed 和错误文本", async () => {
    vi.useFakeTimers();
    const reports: Record<string, unknown>[] = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/notifications/capabilities")) return json({ system_channel: "browser", native_enabled: false, native_error: null });
      if (url.startsWith("/api/v1/notifications?")) return json({ items: [], next_before_id: null, unread_count: 1, watermark: 1 });
      if (url.startsWith("/api/v1/notifications/changes?")) return json({ items: [item], next_after_id: 2, has_more: false, unread_count: 1, watermark: 2 });
      if (url.includes("-pending?")) return json({ items: [] });
      if (url === "/api/v1/notifications/2/deliveries/claim") return json({ notification_id: 2, channel: "browser", claim_id: "claim-2", status: "attempted", attempted_at: "2026-11-20T01:00:01Z", reported_at: null, error: null });
      if (url === "/api/v1/notifications/2/deliveries/report") {
        reports.push(JSON.parse(String(init?.body)) as Record<string, unknown>);
        return json({ notification_id: 2, channel: "browser", claim_id: "claim-2", ...(JSON.parse(String(init?.body)) as object), attempted_at: "2026-11-20T01:00:01Z", reported_at: "2026-11-20T01:00:02Z" });
      }
      throw new Error(`未预期的请求：${init?.method || "GET"} ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    const delivery: NotificationDeliveryPort = { permission: () => "granted", requestPermission: async () => "granted", deliver: async () => { throw new Error("系统通知被拒绝"); } };
    render(<Harness delivery={delivery} />);
    await settlePromises();
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });

    expect(reports).toEqual([{ claim_id: "claim-2", status: "failed", error: "系统通知被拒绝" }]);
    expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith("/deliveries/report"))).toBe(true);
  });

  it("accepted 回报网络失败时不伪报浏览器投递失败", async () => {
    vi.useFakeTimers();
    const reports: Record<string, unknown>[] = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/notifications/capabilities")) return json({ system_channel: "browser", native_enabled: false, native_error: null });
      if (url.startsWith("/api/v1/notifications?")) return json({ items: [], next_before_id: null, unread_count: 1, watermark: 1 });
      if (url.startsWith("/api/v1/notifications/changes?")) return json({ items: [item], next_after_id: 2, has_more: false, unread_count: 1, watermark: 2 });
      if (url.includes("-pending?")) return json({ items: [] });
      if (url === "/api/v1/notifications/2/deliveries/claim") return json({ notification_id: 2, channel: "browser", claim_id: "claim-2", status: "attempted", attempted_at: "2026-11-20T01:00:01Z", reported_at: null, error: null });
      if (url === "/api/v1/notifications/2/deliveries/report") {
        const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
        reports.push(body);
        return body.status === "accepted" ? json({ error: { code: "notification_not_found", message: "回报暂时失败", retryable: true } }, 500) : json(body);
      }
      throw new Error(`未预期的请求：${init?.method || "GET"} ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    const delivery: NotificationDeliveryPort = { permission: () => "granted", requestPermission: async () => "granted", deliver: async () => undefined };
    render(<Harness delivery={delivery} />);
    await settlePromises();
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });

    expect(reports).toEqual([{ claim_id: "claim-2", status: "accepted", error: null }]);
    expect(screen.getByRole("alert").textContent).toContain("回报暂时失败");
  });

  it("原生通知已启用时不申请浏览器权限、不认领浏览器投递", async () => {
    vi.useFakeTimers();
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/notifications/capabilities")) return json({ system_channel: "windows", native_enabled: true, native_error: null });
      if (url.startsWith("/api/v1/notifications?")) return json({ items: [], next_before_id: null, unread_count: 0, watermark: 3 });
      if (url.startsWith("/api/v1/notifications/changes?")) return json({ items: [], next_after_id: 3, has_more: false, unread_count: 0, watermark: 3 });
      throw new Error(`不应调用浏览器投递端点：${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    const delivery: NotificationDeliveryPort = { permission: () => "default", requestPermission: vi.fn(async () => "granted" as const), deliver: vi.fn(async () => undefined) };
    render(<Harness delivery={delivery} />);
    await settlePromises();
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });

    expect(delivery.requestPermission).not.toHaveBeenCalled();
    expect(delivery.deliver).not.toHaveBeenCalled();
    expect(fetchMock.mock.calls.some(([url]) => String(url).includes("/deliveries/claim"))).toBe(false);
  });
});

it.each([true, false])("仅到期列表可触发主动联系，发送前再次核验（允许 %s）", async (allowed) => {
  vi.useFakeTimers();
  const followup = { ...item, kind: "followup", members: [], occurrence_id: null, title: "录用汇报", body: "结果已出" };
  let pending = false;
  const requests: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    requests.push(url);
    if (url.endsWith("/capabilities")) return json({ system_channel: "browser", native_enabled: false });
    if (url.includes("/notifications?")) return json({ items: [], unread_count: 0, watermark: 1 });
    if (url.includes("/changes?")) return json({ items: pending ? [] : [followup], next_after_id: 2, has_more: false, unread_count: 1, watermark: 2 });
    if (url.includes("/background-pending?")) return json({ items: [] });
    if (url.includes("/followup-pending?")) return json({ items: pending ? [followup] : [] });
    if (url.endsWith("/2/deliveries/claim")) return json({ claim_id: "claimed" });
    if (url.endsWith("/2/deliveries/verify")) {
      expect(JSON.parse(String(init?.body))).toEqual({ claim_id: "claimed" });
      return json({ can_deliver: allowed, item: allowed ? { ...followup, body: "最新投影" } : undefined });
    }
    if (url.endsWith("/2/deliveries/report")) return json({});
    throw new Error(url);
  }));
  const delivery: NotificationDeliveryPort = { permission: () => "granted", requestPermission: async () => "granted", deliver: vi.fn() };
  render(<Harness delivery={delivery} />);
  await settlePromises();
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(requests.some((url) => url.endsWith("/claim"))).toBe(false);
  pending = true;
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(requests.filter((url) => url.endsWith("/verify"))).toHaveLength(1);
  expect(delivery.deliver).toHaveBeenCalledTimes(allowed ? 1 : 0);
  if (allowed) expect(delivery.deliver).toHaveBeenCalledWith(expect.objectContaining({ body: "最新投影" }), expect.any(Function));
  expect(requests.filter((url) => url.endsWith("/report"))).toHaveLength(allowed ? 1 : 0);
  expect(screen.getByRole("alert").textContent).toBe("");
});
