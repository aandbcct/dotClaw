import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { OperationsWorkspace } from "./OperationsWorkspace";
import type { Health, Incident, OperationsPage } from "./operationsApi";
import { health, json, maintenance, time } from "./test/operations";

afterEach(() => { vi.unstubAllGlobals(); vi.useRealTimers(); });

function show(initialPage?: OperationsPage) {
  const onOpenTarget = vi.fn();
  render(<OperationsWorkspace initialPage={initialPage} onOpenTarget={onOpenTarget} onOpenNavigation={vi.fn()} />);
  return onOpenTarget;
}

const incident: Incident = {
  component: "source", state: "active", impact: "一项持续关注的采集连接中断。",
  first_seen_at: time, opened_at: time, last_seen_at: time, reason_code: "connection_interrupted",
  affected: ["collector", "background"], coverage: { state: "gap", last_success_at: time, coverage_from: time },
};
function refresh() { fireEvent.click(screen.getByRole("button", { name: "刷新维护状态" })); }

it("按独立组件列出异常、未知与停用，正常项收起，今日用量取个人时区边界", async () => {
  const report: Health = {
    ...health, partial: true,
    checks: [
      { component: "service", state: "ok", reason_code: "online", impact: "入口可用" },
      { component: "history_queue", state: "abnormal", reason_code: "backlog", impact: "正在整理", pending: 6, failed: 2, index_failed_count: 1 },
      { component: "reminders", state: "abnormal", reason_code: "delayed", impact: "扫描延迟 31 秒", since: time, evidence_at: time },
      { component: "background", state: "abnormal", reason_code: "stage_failed", impact: "后台推进失败" },
      { component: "model", state: "unknown", reason_code: "idle", impact: "没有近期调用" },
      { component: "followup", state: "disabled", reason_code: "disabled", impact: "跟进已关闭" },
      { component: "source", state: "abnormal", reason_code: "overdue", impact: "来源逾期", gap: 1, interval: 60, target: "sources" },
      { component: "notification", state: "abnormal", reason_code: "unwritten", impact: "通知未写入" },
    ],
  };
  const mock = maintenance((url) => url.pathname.endsWith("/health") ? json(report) : undefined);
  const open = show();
  expect(await screen.findByText("CNY 0.0128")).toBeTruthy();
  expect(screen.getByText("入口可用").closest("details")?.open).toBe(false);
  for (const text of ["扫描延迟 31 秒", "后台推进失败", "跟进已关闭", "没有近期调用", "通知未写入", "待整理 6 · 失败批次 2 · 索引失败 1"]) {
    expect(screen.getByText(text)).toBeTruthy();
  }
  expect(screen.getByText(/记录不全/)).toBeTruthy();
  expect(screen.queryByText("全部正常")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "查看来源采集" }));
  expect(open).toHaveBeenCalledWith("sources");
  expect(mock).toHaveBeenCalledTimes(2);
  const params = new URL(String(mock.mock.calls[1][0]), window.location.origin).searchParams;
  expect([params.get("start"), params.get("end")]).toEqual(["2026-12-26T16:00:00.000Z", "2026-12-27T16:00:00.000Z"]);
  for (const [, init] of mock.mock.calls) {
    expect(init?.headers).toEqual({ "X-DotClaw-Operations": "1" });
    expect(init?.cache).toBe("no-store");
    expect(init?.redirect).toBe("error");
    expect(init?.method ?? "GET").toBe("GET");
  }
});

it("确认同一告警的历史缺口和恢复证据，停用与恢复分开，失权清空旧详情", async () => {
  let detail = incident;
  let hidden = false;
  const mock = maintenance(({ pathname }) => {
    if (pathname.endsWith("/health")) return json({ ...health, active_incidents: [{ ...incident, notification_id: 8 }] });
    if (pathname.endsWith("/incidents/8")) return hidden ? json({ error: "私有错误" }, 404) : json(detail);
  });
  show();
  fireEvent.click(await screen.findByRole("button", { name: /查看详情/ }));
  await screen.findByText("来源采集 · 持续中");
  expect(screen.getByText(/受影响环节 · 采集唤醒、后台推进/)).toBeTruthy();
  expect(screen.getByText("历史采集有明确缺口。")).toBeTruthy();
  detail = { ...incident, state: "resolved", resolved_at: time, close_reason: "collected",
    coverage: { state: "gap", resumed_from: time } };
  refresh();
  await screen.findByText("来源采集 · 已恢复");
  expect(screen.getByText("恢复时间")).toBeTruthy();
  expect(screen.getByText("历史采集有明确缺口。")).toBeTruthy();
  detail = { ...incident, state: "stopped", resolved_at: time, coverage: { state: "unknown" } };
  refresh();
  await screen.findByText("来源采集 · 已停止关注");
  expect(screen.getByText("历史采集连续性未知。")).toBeTruthy();
  expect(screen.queryByText("恢复时间")).toBeNull();
  detail = { ...incident, coverage: undefined, affected: [] };
  refresh();
  await waitFor(() => expect(screen.queryByText("来源采集覆盖")).toBeNull());
  expect(screen.getByText(incident.impact)).toBeTruthy();
  expect(screen.queryByRole("button", { name: "返回原处理入口" })).toBeNull();
  hidden = true;
  refresh();
  await screen.findByText("记录不存在或已不可见。");
  expect(screen.queryByText(incident.impact)).toBeNull();
  expect(screen.queryByText("私有错误")).toBeNull();
  expect(mock.mock.calls.every(([, init]) => (init?.method ?? "GET") === "GET")).toBe(true);
});

it("备份只读，区分无回执、已验证和计量遗漏，离线命令无网页执行入口", async () => {
  let verified = false;
  const mock = maintenance(({ pathname }) => pathname.endsWith("/backup-status") ? json({
    categories: ["business", "usage", "jobs", "skills_0"], omissions: ["credentials", "derived_indexes"],
    partial: !verified, last_verified_backup: verified ? { checked_at: time, program: "1.2", schema: 13, usage: false } : null,
  }) : undefined);
  show({ kind: "backup" });
  await screen.findByText(/最近验证时间未知/);
  expect(screen.getByText(/个人事务库、计量库、后台工作产物/)).toBeTruthy();
  expect(screen.getByText(/凭据、派生索引/)).toBeTruthy();
  expect(screen.getByText(/restore stage --from/)).toBeTruthy();
  expect(screen.getByText(/restore rollback --change/)).toBeTruthy();
  verified = true;
  refresh();
  expect(await screen.findByText(/程序版本 1.2 · 数据版本 13 · 未包含计量库/)).toBeTruthy();
  expect(screen.queryByRole("button", { name: /执行|创建|启用|切换|回退/ })).toBeNull();
  expect(mock.mock.calls.every(([url, init]) => /operations\/(backup-status|health)$/.test(String(url)) && !init?.body)).toBe(true);
});

it("独立计时识别过期，断线保留上次检查时间，存储不可用不冒充空历史", async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date(time));
  let mode = "ok";
  const mock = maintenance(({ pathname }) => {
    if (!pathname.endsWith("/health")) return;
    if (mode === "offline") throw new TypeError("不应呈现的底层错误");
    if (mode === "storage") return json({}, 503);
    return json(health);
  });
  await act(async () => { show(); });
  for (let tick = 1; tick <= 3; tick++) {
    await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    expect(mock.mock.calls.filter(([url]) => String(url).endsWith("health"))).toHaveLength(tick + 1);
  }
  expect(screen.queryByText(/检查已中断/)).toBeNull();
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(screen.getByText(/检查已中断/)).toBeTruthy();
  mode = "offline";
  await act(async () => { refresh(); });
  expect(screen.getByText(/上次检查.*已过期/)).toBeTruthy();
  expect(screen.getByText(/断开观察不会停止运行/)).toBeTruthy();
  expect(screen.queryByText(/不应呈现的底层错误/)).toBeNull();
  expect(screen.getByText("本机离线操作")).toBeTruthy();
  mode = "storage";
  await act(async () => { refresh(); });
  expect(screen.getByText(/本机存储暂不可用/)).toBeTruthy();
  expect(screen.queryByText(/没有符合条件/)).toBeNull();
  expect(mock.mock.calls.filter(([url]) => String(url).endsWith("health"))).toHaveLength(6);
});

it("入口 403 后不尝试下钻或绕过鉴权", async () => {
  const mock = maintenance(() => json({ error: "unsafe" }, 403));
  show({ kind: "runs", runId: "private-run" });
  await screen.findByText(/仅限已授权的本机/);
  expect(screen.queryByText(/private-run|unsafe/)).toBeNull();
  expect(screen.queryByRole("button", { name: "刷新维护状态" })).toBeNull();
  await waitFor(() => expect(mock).toHaveBeenCalledTimes(1));
});
