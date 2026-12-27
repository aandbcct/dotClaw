import { fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { App } from "../App";
import { localOperations, operationsGet, operationsRequest } from "../operationsApi";
import { OperationsWorkspace } from "../OperationsWorkspace";
import { json, time } from "../test/operations";
import { desktopFixture } from "../test/operationsDesktop";
import { apiFetch, bindDesktop } from "./transport";

vi.mock("@tauri-apps/api/core", () => ({ invoke: vi.fn(), isTauri: () => true }));
afterEach(() => { vi.unstubAllGlobals(); localStorage.clear(); sessionStorage.clear(); });

it("桌面未绑定和外部连接都拒绝维护请求，回环地址和本机头不能替代绑定", async () => {
  const unbound = vi.fn();
  vi.stubGlobal("fetch", unbound);
  const loopback = { hostname: "127.0.0.1", protocol: "http:" };
  expect(localOperations(loopback)).toBe(false);
  expect(new Headers(operationsRequest().headers).has("X-DotClaw-Operations")).toBe(false);
  const view = render(<OperationsWorkspace onOpenNavigation={vi.fn()} onOpenTarget={vi.fn()} />);
  expect(view.container.childElementCount).toBe(0);
  await expect(operationsGet("/health", new AbortController().signal)).rejects.toMatchObject({ status: 403 });
  expect(() => apiFetch("/api/v1/operations/health")).toThrow("尚未绑定");
  expect(unbound).not.toHaveBeenCalled();
  view.unmount();

  bindDesktop({ port: 31416, token: "test-remote", scope: "external-partition" });
  const reminder = { id: 7, kind: "reminder", title: "原有业务通知", body: "已预约", created_at: time,
    read_at: time, members: [], deliveries: [] };
  const alert = { ...reminder, id: 8, kind: "operations", title: "不可见的本机告警" };
  const { desktop, fetcher } = desktopFixture("external", (path) => {
    if (path === "/notifications") return json({ items: [alert, reminder], next_before_id: null, watermark: 8, unread_count: 0 });
    if (path === "/notifications/7") return json(reminder);
  });
  expect(localOperations(loopback)).toBe(false);
  render(<App desktop={desktop} />);
  const button = (name: string | RegExp) => screen.findByRole("button", { name });
  expect(screen.queryByRole("button", { name: /运行维护/ })).toBeNull();
  fireEvent.click(await button("快速跳转"));
  const search = await screen.findByRole("dialog");
  expect(within(search).queryByText(/运行维护/)).toBeNull();
  fireEvent.keyDown(search, { key: "Escape" });
  fireEvent.click(await button("通知"));
  fireEvent.click(await button(/原有业务通知/));
  expect(await screen.findByRole("heading", { name: "原有业务通知" })).toBeTruthy();
  expect(screen.queryByText(/不可见的本机告警|查看故障详情/)).toBeNull();
  await expect(operationsGet("/health", new AbortController().signal)).rejects.toMatchObject({ status: 403 });
  expect(() => apiFetch("/api/v1/operations/health")).toThrow("不允许访问运行维护");
  await apiFetch("/api/v1/notifications", { headers: { "X-DotClaw-Operations": "1" } });
  for (const [url, init] of fetcher.mock.calls) {
    expect(String(url)).not.toMatch(/\/operations\/|\/notifications\/8/);
    expect(new Headers(init?.headers).has("X-DotClaw-Operations")).toBe(false);
    expect(new Headers(init?.headers).get("Authorization")).toBe("Bearer test-remote");
  }
});
