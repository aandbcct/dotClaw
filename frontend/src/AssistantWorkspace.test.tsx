import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { AssistantWorkspace } from "./AssistantWorkspace";
import type { FollowupMessage, FollowupMessagesPage } from "./types";

const mocks = vi.hoisted(() => ({ listAssistantFollowupMessages: vi.fn() }));

vi.mock("./api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./api")>()),
  listAssistantFollowupMessages: mocks.listAssistantFollowupMessages,
}));
vi.mock("./ChatWorkspace", () => ({
  ChatWorkspace: ({ followupMessages, onLoadOlderFollowups, externalError }: {
    followupMessages: FollowupMessage[];
    onLoadOlderFollowups: () => void;
    externalError: string;
  }) => <div>
    <output data-testid="followup-ids">{followupMessages.map((item) => item.id).join(",")}</output>
    <button onClick={onLoadOlderFollowups}>更早</button>
    {externalError && <p role="alert">{externalError}</p>}
  </div>,
}));
vi.mock("./useDraft", () => ({ useDraft: () => ({ draft: "", setDraft: vi.fn(), storageFailed: false }) }));
vi.mock("./useAssistantResults", () => ({ useAssistantResults: () => ({ results: {}, errors: {}, loading: false, refreshRun: vi.fn(), previewFor: vi.fn(), retryPreview: vi.fn() }) }));

afterEach(() => { mocks.listAssistantFollowupMessages.mockReset(); });

function item(id: number): FollowupMessage {
  return { id, kind: "followup", created_at: "2026-11-27T08:00:00Z", body: `跟进 ${id}`, task_refs: [{ id: "task-1", title: "验收事务" }], read_at: null, superseded_at: null, delivery_summary: { attempted: 0, accepted: 0, failed: 0, skipped: 0 } };
}

function page(items: FollowupMessage[], nextBefore: number | null): FollowupMessagesPage {
  return { items, next_after_id: null, next_before_id: nextBefore };
}

it("同步超过两页的新增跟进，失败重试仍从已消费游标继续且不漏项", async () => {
  let failFirstIncrement = true;
  mocks.listAssistantFollowupMessages.mockImplementation(async ({ after_id, limit }: { after_id?: number; limit: number }) => {
    if (after_id === undefined) return page(Array.from({ length: 50 }, (_, index) => item(index + 51)), 50);
    if (after_id === 100 && failFirstIncrement) {
      failFirstIncrement = false;
      throw new Error("增量暂时失败");
    }
    const start = after_id + 1;
    return page(Array.from({ length: Math.min(limit, 225 - start + 1) }, (_, index) => item(start + index)), null);
  });
  const workspace = { selectedId: null, views: {}, view: { messages: [], runId: null }, upsert: vi.fn(), open: vi.fn() };
  const props = {
    workspace: workspace as never,
    active: false,
    theme: "light" as const,
    onToggleTheme: vi.fn(),
    onOpenNavigation: vi.fn(),
    onFocusTask: vi.fn(),
    onOperationsCommitted: vi.fn(),
  };
  const { rerender } = render(<AssistantWorkspace {...props} notificationRevision={0} />);
  await waitFor(() => expect(screen.getByTestId("followup-ids").textContent).toContain("100"));

  rerender(<AssistantWorkspace {...props} notificationRevision={1} />);
  await screen.findByRole("alert");
  expect(mocks.listAssistantFollowupMessages.mock.calls.filter(([query]) => query.after_id !== undefined).map(([query]) => query.after_id)).toEqual([100]);

  rerender(<AssistantWorkspace {...props} notificationRevision={2} />);
  await waitFor(() => expect(screen.getByTestId("followup-ids").textContent).toContain("225"));
  expect(mocks.listAssistantFollowupMessages.mock.calls.filter(([query]) => query.after_id !== undefined).map(([query]) => query.after_id)).toEqual([100, 100, 150, 200]);
  expect(screen.getByTestId("followup-ids").textContent?.split(",")).toHaveLength(175);
  expect(screen.getByTestId("followup-ids").textContent?.split(",").map(Number)).toEqual(Array.from({ length: 175 }, (_, index) => index + 51));
});
