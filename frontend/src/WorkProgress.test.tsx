import { act, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { WorkProgress } from "./WorkProgress";
import { useAssistantReading } from "./useAssistantReading";
import { useDraft } from "./useDraft";

const api = vi.hoisted(() => ({ getWork: vi.fn(), controlWork: vi.fn(), readAssistantHistory: vi.fn(), getAssistantFollowupMessage: vi.fn() }));
vi.mock("./api", () => api);
const item = { kind: "job" as const, target: "train" };
const work = { ...item, title: "查车", version: 4, progress_version: 3, generation: 1,
  calls: [], executions: [], state: "user", done: [], retained: [], steps: ["车次", "票价", "车站"] };

afterEach(() => {
  vi.restoreAllMocks();
  vi.resetAllMocks();
  localStorage.clear();
});

it("只交还明确选中的步骤，冲突时不重发", async () => {
  api.getWork.mockResolvedValue(work);
  api.controlWork.mockRejectedValue(new Error("版本已过期"));
  render(<WorkProgress item={item} />);
  await screen.findByText("由你处理");
  for (const [index, value] of ["done", "retain", "return"].entries())
    fireEvent.change(screen.getAllByRole("combobox")[index], { target: { value } });
  fireEvent.click(screen.getByRole("button", { name: "只交还选中步骤" }));
  await screen.findByText(/版本已过期/);
  expect(api.controlWork).toHaveBeenCalledWith(expect.objectContaining({
    ...item, version: 4, progress_version: 3, done: ["车次"], retain: ["票价"], remaining: ["车站"],
  }));
  expect(api.controlWork).toHaveBeenCalledTimes(1);
  expect(api.getWork).toHaveBeenCalledTimes(2);
});

it("迟到的旧话题引用不会露出，失效的引用保留用户草稿", async () => {
  let complete!: (value: unknown) => void;
  api.readAssistantHistory.mockImplementationOnce(() => new Promise(resolve => { complete = resolve; }))
    .mockRejectedValueOnce(Object.assign(new Error("不可用"), { status: 403 }));
  const { result, rerender } = renderHook((topic: string) => {
    const id = "assistant:personal:topic:" + topic;
    return { reading: useAssistantReading(id, true, 0, undefined, topic), draft: useDraft(id) };
  }, { initialProps: "甲" });
  act(() => result.current.draft.setDraft("本机甲"));
  rerender("乙");
  act(() => result.current.draft.setDraft("本机乙"));
  await waitFor(() => expect(result.current.reading.error).toContain("无法核实"));
  await act(async () => complete({ target: { kind: "topic", id: "甲" }, records: [{ text: "过期正文" }] }));
  expect(result.current.reading.reference).toBeNull();
  expect(result.current.draft.draft).toBe("本机乙");
  expect(JSON.stringify(localStorage)).not.toContain("过期正文");
});

it("读取合法引用后仅保存类型和编号，保存失败不清空输入", async () => {
  api.readAssistantHistory.mockResolvedValue({ target: { kind: "topic", id: "1" }, records: [{ text: "只在内存中的内容" }] });
  const { result } = renderHook(() => ({
    reading: useAssistantReading("assistant:personal:topic:1", true, 0, undefined, "1"),
    draft: useDraft("assistant:personal:topic:1"),
  }));
  await waitFor(() => expect(result.current.reading.reference?.title).toBe("只在内存中的内容"));
  expect(JSON.stringify(localStorage)).not.toContain("只在内存中的内容");
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("配额不足"); });
  act(() => result.current.draft.setDraft("待保存的内容"));
  expect(result.current.draft.storageFailed).toBe(true);
  expect(result.current.draft.draft).toBe("待保存的内容");
});
