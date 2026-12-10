import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { AssistantHistory } from "./AssistantHistory";
const api = vi.hoisted(() => ({ episodes: vi.fn(), turns: vi.fn(), topics: vi.fn() }));
vi.mock("./api", async (original) => ({ ...(await original<typeof import("./api")>()), getAssistantEpisodes: api.episodes, getAssistantTurns: api.turns, getAssistantTopics: api.topics }));
vi.mock("./Dialog", () => ({ Dialog: ({ children }: { children: React.ReactNode }) => <div>{children}</div> }));
it("查看旧段只读，明确继续才交出引用", async () => {
  api.episodes.mockResolvedValue({ items: [{ id: "ep-old", title: "旧交谈", started_at: "2030-01-01T00:00:00Z", turn_count: 1 }], next_cursor: null });
  api.turns.mockResolvedValue({ items: [{ id: "turn-old", user_text: "历史问题", assistant_text: "历史回答", accepted_at: "2030-01-01T00:00:00Z", outcome: "completed", reply_to_notification: null, work_refs: [] }], next_cursor: null });
  const onContinue = vi.fn(), onClose = vi.fn();
  render(<AssistantHistory onClose={onClose} onContinue={onContinue} onOpenWork={vi.fn()} />);
  fireEvent.click(await screen.findByRole("button", { name: /旧交谈/ }));
  await screen.findByText("历史问题");
  expect(onContinue).not.toHaveBeenCalled(); expect(onClose).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "继续这段" }));
  expect(onContinue).toHaveBeenCalledWith({ kind: "episode", id: "ep-old" }, "旧交谈");
  await waitFor(() => expect(onClose).toHaveBeenCalledOnce());
});


it("切换旧段时立即移除上一段正文，目标加载失败也不挂错原文", async () => {
  api.episodes.mockResolvedValue({ items: [{ id: "first", title: "第一段", started_at: "2030-01-01T00:00:00Z", turn_count: 1 }, { id: "second", title: "第二段", started_at: "2030-01-02T00:00:00Z", turn_count: 1 }], next_cursor: null });
  api.turns.mockResolvedValueOnce({ items: [{ id: "old-turn", user_text: "第一段独有原文", assistant_text: "回答", accepted_at: "2030-01-01T00:00:00Z", outcome: "completed", work_refs: [] }], next_cursor: null });
  let fail!: (reason: Error) => void;
  api.turns.mockImplementationOnce(() => new Promise((_resolve, reject) => { fail = reject; }));
  render(<AssistantHistory onClose={vi.fn()} onContinue={vi.fn()} onOpenWork={vi.fn()} />);
  fireEvent.click(await screen.findByRole("button", { name: /第一段/ }));
  await screen.findByText("第一段独有原文");
  fireEvent.click(screen.getByRole("button", { name: /第二段/ }));
  expect(screen.queryByText("第一段独有原文")).toBeNull();
  fail(new Error("目标段读取失败"));
  await screen.findByText(/目标段读取失败/);
  expect(screen.queryByText("第一段独有原文")).toBeNull();
});
