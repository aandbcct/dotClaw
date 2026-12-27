import { vi } from "vitest";
import type { Attempt, Health, RunDetail, UsagePage } from "../operationsApi";

export const time = "2026-12-26T16:12:00Z";
export const health: Health = {
  observed_at: time, generation: "first", timezone: "Asia/Shanghai", checks: [],
  active_incidents: [], last_verified_backup: null, partial: false,
};
export const attempt: Attempt = {
  call_id: "call-one", attempt_id: "attempt-one", ordinal: 1, purpose: "workbench",
  provider: "local-provider", requested_model: "requested", routed_model: "route-a", response_model: "response-a",
  outcome: "success", started_at: time, ended_at: time, run_id: "child", root_run_id: "root",
  input_tokens: 1000, cached_input_tokens: 400, output_tokens: 200, usage_source: "provider",
  currency: "CNY", amount: "0.0128", price_version: "v1",
  unit_rates: { input_per_million: "10", cached_per_million: "2", output_per_million: "30" },
};
export const run: RunDetail = {
  run_id: "child", root_run_id: "root", purpose: "workbench", state: "waiting_approval",
  started_at: time, committing: false, partial: false, issues: [], related_runs: [],
  steps: [], attempts: [attempt], legacy: [],
};
export const usage: UsagePage = {
  partial: false, gaps: [], enabled_at: time, attempts: [attempt], next_cursor: null, groups: [],
  totals: {
    calls: 1, attempts: 1, usage_complete: 1, priced: 1, missing_price: 0, missing_usage: 0, unpriced: 0,
    input_tokens: 1000, output_tokens: 200, amounts: { CNY: "0.0128" },
  },
};
export const json = (data: unknown, status = 200) => new Response(JSON.stringify(data), {
  status, headers: { "Content-Type": "application/json" },
});

export function maintenance(handle: (url: URL) => Response | Promise<Response> | undefined) {
  const mock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), window.location.origin);
    if (url.origin !== window.location.origin || !url.pathname.startsWith("/api/v1/operations/") ||
        (init?.method ?? "GET") !== "GET") throw new Error("不允许外连或写入");
    const response = handle(url);
    if (response) return response;
    if (url.pathname.endsWith("/health")) return json(health);
    if (url.pathname.endsWith("/usage")) return json(usage);
    if (url.pathname.endsWith("/runs/child")) return json(run);
    throw new Error(`未预期的维护请求 ${url}`);
  });
  vi.stubGlobal("fetch", mock);
  return mock;
}
