import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { AssistantFollowupMessage } from "./AssistantFollowupMessage";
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
