// @vitest-environment-options {"url":"https://remote.example.test/?local=1&operations=1"}
import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { App } from "./App";
import { getNotification, getNotificationChanges, markNotificationRead } from "./api";
import { OperationsWorkspace } from "./OperationsWorkspace";
import { localOperations, operationsGet } from "./operationsApi";
import { json, time } from "./test/operations";

afterEach(() => { vi.unstubAllGlobals(); localStorage.clear(); });

it("外部网页不展示入口、不获取维护数据，通知经过原有业务链路且无本机请求头", async () => {
  const business = { id: 4, title: "业务通知", body: "原业务可读", kind: "reminder", created_at: time,
    members: [], deliveries: [], read_at: time };
  const mock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/notifications/capabilities")) return json({ native_enabled: false, system_channel: "browser" });
    if (url.includes("/notifications?")) return json({
      items: [business], next_before_id: null, unread_count: 0, watermark: 4,
    });
    if (url.includes("/notifications/changes?")) return json({ items: [business], next_after_id: 4, watermark: 4, unread_count: 0, has_more: false });
    if (url.includes("/notifications/4")) return json(business);
    if (url.endsWith("/options")) return json({ agents: [], models: [], default_agent_id: null, default_model: null });
    if (url.endsWith("/sessions")) return json([]);
    if (url.includes("/assistant/followup-messages")) return json({ items: [], next_before_id: null, next_after_id: null });
    if (url.endsWith("/assistant/state")) return json({ current_episode: null, active_turn: null, focus: null,
      organizing: { pending: 0, failed: 0, failed_batch_ids: [], index_failed_turn_ids: [] } });
    throw new Error("未预期请求");
  });
  vi.stubGlobal("fetch", mock);
  localStorage.setItem("dotclaw.operations", "1");
  expect(localOperations()).toBe(false);
  render(<><App /><OperationsWorkspace onOpenNavigation={vi.fn()} onOpenTarget={vi.fn()} /></>);
  fireEvent.click(await screen.findByRole("button", { name: "通知" }));
  expect(await screen.findByRole("button", { name: /业务通知/ })).toBeTruthy();
  expect(screen.queryByText("运行维护")).toBeNull();
  expect(screen.queryByText("查看故障详情")).toBeNull();
  await getNotificationChanges(2);
  await getNotification(4);
  await markNotificationRead(4);
  await expect(operationsGet("/health", new AbortController().signal)).rejects.toMatchObject({ status: 403 });
  expect(mock.mock.calls.some(([url]) => String(url).includes("/operations/"))).toBe(false);
  for (const [, init] of mock.mock.calls) expect(new Headers(init?.headers).has("X-DotClaw-Operations")).toBe(false);
});
