import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { AssistantFollowupMessage } from "./AssistantFollowupMessage";
import { EventText } from "./FollowupEvidence";
import type { FollowupMessage } from "./types";

it("将投递诊断折叠起来，正文保持聚焦跟进内容", () => {
  const message: FollowupMessage = {
    id: 10,
    kind: "followup",
    created_at: "2030-01-02T10:00:00Z",
    body: "笔试结果出来了吗？",
    task_refs: [{ id: "task-1", title: "笔试" }],
    read_at: null,
    superseded_at: null,
    delivery_summary: { attempted: 1, accepted: 0, failed: 1, skipped: 0 },
  };
  const view = render(<AssistantFollowupMessage message={message} onReply={vi.fn()} onOpenTask={vi.fn()} />);
  expect(screen.getByText("笔试结果出来了吗？")).toBeTruthy();
  const details = view.container.querySelector("details");
  expect(details?.open).toBe(false);
  fireEvent.click(screen.getByText("投递详情"));
  expect(details?.open).toBe(true);
  expect(screen.getByText(/尝试 1 · 已接受 0 · 失败 1 · 跳过 0/)).toBeTruthy();
});

const report: FollowupMessage = {
  id: 31, kind: "followup", strategy: "awareness", purpose: "report", created_at: "2030-01-02T10:00:00Z",
  body: "周五入职", task_refs: [], read_at: null, superseded_at: "2030-01-03T10:00:00Z", superseded_by_id: 32,
  check_id: "check-1", basis_status: "available", can_reply: true,
  delivery_summary: { attempted: 0, accepted: 1, failed: 0, skipped: 0 },
};

it("事件标题和正文完全相同时只显示一次，正文含额外信息时完整保留", () => {
  const event = {
    id: "e1", source_id: "mail", observed_at: report.created_at, occurred_at: null,
    fields: { title: "材料提交时间有变", text: "材料提交时间有变" }, status: "applied",
    previous_event_id: null, revision: 1, check_id: "check-1", notification_id: 31, current: null,
  };
  const view = render(<EventText event={event} />);
  expect(screen.getAllByText(event.fields.title)).toHaveLength(1);
  const text = "材料提交时间有变，请于周一前提交。";
  view.rerender(<EventText event={{ ...event, fields: { ...event.fields, text } }} />);
  expect(screen.getByText(event.fields.title)).toBeTruthy();
  expect(screen.getByText(text)).toBeTruthy();
  expect(event.fields.text).toBe(event.fields.title);
});

it.each(["https://user:password@example.org/news", "https://[", "javascript:alert(1)"])(
  "依据的原文地址无效或含凭据时仍展示文字，隐藏链接 %s", (url) => {
    render(<EventText event={{
      id: "e1", source_id: "mail", observed_at: report.created_at, occurred_at: null,
      fields: { text: "报名通过", url }, status: "applied", previous_event_id: null, revision: 1,
      check_id: "check-1", notification_id: 31, current: null,
    }} />);
    expect(screen.getByText("报名通过")).toBeTruthy();
    expect(screen.queryByRole("link")).toBeNull();
  },
);

it("无事务的汇报可引用，保留原文并按需读取更正依据", async () => {
  const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
    const event = { id: "event", fields: { text: "通知原文", url: "javascript:alert(1)" }, observed_at: report.created_at };
    if (String(input) === "/api/v1/awareness/reports/31") return Response.json({
      ...report, notification_id: 31, events: [event], attentions: [],
      current: { check_id: "check-2", event_id: "event/2", summary: "已改为周一入职" },
    });
    if (String(input) === "/api/v1/awareness/events/event%2F2") return Response.json({
      ...event, id: "event/2", fields: { text: "更正通知", url: "https://example.org/news" },
    });
    throw new Error(String(input));
  });
  try {
    const reply = vi.fn(), open = vi.fn();
    render(<AssistantFollowupMessage message={report} onReply={reply} onOpenTask={vi.fn()} onOpenMessage={open} />);
    expect(fetch).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "查看依据与最新进展" }));
    expect(await screen.findByText("已改为周一入职")).toBeTruthy();
    expect(screen.getByText("周五入职")).toBeTruthy();
    expect(screen.getByText("通知原文")).toBeTruthy();
    expect(screen.getByText("更正通知")).toBeTruthy();
    expect(screen.getAllByRole("link")).toHaveLength(1);
    expect(screen.getByRole("link").getAttribute("href")).toBe("https://example.org/news");
    fireEvent.click(screen.getByRole("button", { name: "查看替代消息" }));
    expect(open).toHaveBeenCalledWith(32);
    fireEvent.click(screen.getByRole("button", { name: "回复这条跟进" }));
    expect(reply).toHaveBeenCalledWith(31, "助理汇报");
  } finally { fetch.mockRestore(); }
});

it("合法空引用只问历史原文，权限撤回则不再提供回复", () => {
  const old = { ...report, strategy: null, purpose: null, superseded_at: null, superseded_by_id: null,
    check_id: null, basis_status: "unavailable" as const };
  const reply = vi.fn();
  const view = render(<AssistantFollowupMessage message={old} onReply={reply} onOpenTask={vi.fn()} />);
  expect(screen.getByText(/原始依据不可用/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "询问原文" }));
  expect(reply).toHaveBeenCalledWith(31, "历史跟进");
  view.rerender(<AssistantFollowupMessage message={{ ...old, can_reply: false, body: "无权读取" }} onReply={reply} onOpenTask={vi.fn()} />);
  expect(screen.queryByRole("button")).toBeNull();
  expect(screen.queryByText("周五入职")).toBeNull();
});

it("同一条历史汇报展开期间重新验权，区分最新事件和汇报本身撤权", async () => {
  const denied = vi.fn();
  const forbidden = () => Response.json({ error: { code: "forbidden", message: "已撤权" } }, { status: 403 });
  const fetch = vi.spyOn(globalThis, "fetch")
    .mockResolvedValueOnce(Response.json({ ...report, summary: "旧判断仍获授权", events: [], attentions: [],
      current: { check_id: "c2", event_id: "e2", summary: "不可见的最新进展" } }))
    .mockResolvedValueOnce(forbidden())
    .mockResolvedValueOnce(forbidden());
  try {
    const props = { message: report, onReply: vi.fn(), onOpenTask: vi.fn(), onOpenMessage: vi.fn(), onDenied: denied };
    const view = render(<AssistantFollowupMessage {...props} revision={1} />);
    fireEvent.click(screen.getByRole("button", { name: "查看依据与最新进展" }));
    expect(await screen.findByText("旧判断仍获授权")).toBeTruthy();
    expect(screen.queryByText("不可见的最新进展")).toBeNull();
    expect(screen.queryByRole("button", { name: "查看替代消息" })).toBeNull();
    expect(denied).not.toHaveBeenCalled();
    view.rerender(<AssistantFollowupMessage {...props} revision={2} />);
    expect(await screen.findByText("当前无权查看依据。")).toBeTruthy();
    expect(denied).toHaveBeenCalledExactlyOnceWith(31, expect.objectContaining({ status: 403 }));
    expect(screen.queryByText("旧判断仍获授权")).toBeNull();
  } finally { fetch.mockRestore(); }
});
