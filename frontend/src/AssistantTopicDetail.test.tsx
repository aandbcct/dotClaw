import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { AssistantTopicDetail } from "./AssistantTopicDetail";
const api = vi.hoisted(() => ({ topic: vi.fn(), sources: vi.fn() }));
vi.mock("./api", async (original) => ({ ...(await original<typeof import("./api")>()), getAssistantTopic: api.topic, getAssistantTopicSources: api.sources }));
it("dirty话题不展示旧概要，来源跳转保持精确轮次", async () => {
  api.topic.mockResolvedValue({ id: "topic-1", title: "研究", scope_text: "论文", summary_state: "dirty", summary: { goal: { text: "过期概要" } }, coverage: { covered_fragments: 0, linked_fragments: 1, global_unorganized_turns: 1 }, work_refs: [] });
  api.sources.mockResolvedValue({ items: [{ ref: { turn_id: "turn-1", role: "user", start_char: 3 }, episode_id: "episode-1", accepted_at: "2030-01-01T00:00:00Z", text: "准确片段" }], next_cursor: null });
  const onContinue = vi.fn(), onOpenEpisode = vi.fn();
  render(<AssistantTopicDetail id="topic-1" onContinue={onContinue} onOpenEpisode={onOpenEpisode} onOpenWork={vi.fn()} />);
  await screen.findByText("准确片段");
  expect(screen.queryByText("过期概要")).toBeNull(); expect(onContinue).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "查看交谈段" }));
  expect(onOpenEpisode).toHaveBeenCalledWith("episode-1", "turn-1");
  fireEvent.click(screen.getByRole("button", { name: "继续这个话题" }));
  expect(onContinue).toHaveBeenCalledWith({ kind: "topic", id: "topic-1" }, "研究");
});
