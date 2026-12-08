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
