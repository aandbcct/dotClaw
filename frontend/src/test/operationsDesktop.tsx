import { vi } from "vitest";
import { DesktopLayout } from "../desktop/DesktopLayout";
import type { DesktopControls } from "../desktop/DesktopRoot";
import { health, json, run, usage } from "./operations";

// 整个桌面工作台只接入本地响应替身，测试不启动真实桌面或本机服务。
export function desktopFixture(mode: DesktopControls["mode"], handle: (path: string) => Response | Promise<Response> | undefined) {
  const desktop: DesktopControls = {
    mode, connection: null, options: null,
    layout: (props) => <DesktopLayout {...props} local={mode === "local"} host="external.invalid" notice="" clearNotice={vi.fn()} />,
  };
  const fetcher = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
    const url = new URL(String(input));
    const path = url.pathname.replace("/api/v1", "");
    const override = handle(path);
    if (override) return override;
    if (path === "/options") return json({ agents: [], models: [], default_agent_id: "default", default_model: null });
    if (path === "/sessions") return json([]);
    if (path === "/assistant/state") return json({ current_episode: null, active_turn: null, focus: null,
      organizing: { pending: 0, failed: 0, failed_batch_ids: [], index_failed_turn_ids: [], index_failed_count: 0 } });
    if (path === "/notifications/capabilities") return json({ system_channel: "windows", native_enabled: true });
    if (path === "/operations/health") return json(health);
    if (path === "/operations/usage") return json(usage);
    if (path === "/operations/runs") return json({ items: [run], next_cursor: null, partial: false });
    if (path === "/operations/runs/child") return json(run);
    return json({ items: [], next_before_id: null, next_after_id: 0, has_more: false, unread_count: 0, watermark: 0 });
  });
  vi.stubGlobal("fetch", fetcher);
  return { desktop, fetcher };
}
