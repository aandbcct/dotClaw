import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { ChatWorkspace } from "./ChatWorkspace";
const api = vi.hoisted(() => ({ create: vi.fn(), options: vi.fn() }));
vi.mock("./api", async (original) => ({ ...(await original<typeof import("./api")>()), createSession: api.create, getWorkspaceOptions: api.options }));
it("普通工作台保留首条消息的创建及默认模型选择", async () => {
  api.options.mockResolvedValue({ models: ["chat"], agents: [], default_model: "chat", default_agent_id: "default" });
  api.create.mockResolvedValue({ id: "session-created", title: "新对话", model: "chat", agent_id: "default" });
  const send = vi.fn().mockResolvedValue(undefined), open = vi.fn().mockResolvedValue(undefined), upsert = vi.fn(), setDraft = vi.fn();
  const workspace = { selected: null, selectedId: null, loading: false, loadError: "", view: { messages: [], phase: "idle", activity: null, activitiesByRunId: {}, activeMessageId: null, abandoningRunId: null, loading: false, error: "", detached: false }, isStreaming: () => false, send, open, upsert } as never;
  render(<ChatWorkspace workspace={workspace} draft="第一条消息" setDraft={setDraft} storageFailed={false} theme="light" onToggleTheme={vi.fn()} onOpenNavigation={vi.fn()} />);
  fireEvent.click(screen.getByRole("button", { name: "发送消息" }));
  await waitFor(() => expect(send).toHaveBeenCalledWith("session-created", "第一条消息"));
  expect(api.create).toHaveBeenCalledExactlyOnceWith({ agent_id: "default", model: "chat" });
  expect(open).toHaveBeenCalledOnce(); expect(upsert).toHaveBeenCalledOnce();
});


it("创建尚未完成时继续编辑草稿，创建失败不能回写旧输入", async () => {
  api.options.mockResolvedValue({ models: ["chat"], agents: [], default_model: "chat", default_agent_id: "default" });
  let fail!: (reason: Error) => void;
  api.create.mockImplementationOnce(() => new Promise((_resolve, reject) => { fail = reject; }));
  const setDraft = vi.fn();
  const workspace = { selected: null, selectedId: null, loading: false, loadError: "", view: { messages: [], phase: "idle", activity: null, activitiesByRunId: {}, activeMessageId: null, abandoningRunId: null, loading: false, error: "", detached: false }, isStreaming: () => false } as never;
  const props = { workspace, setDraft, storageFailed: false, theme: "light" as const, onToggleTheme: vi.fn(), onOpenNavigation: vi.fn() };
  const { rerender } = render(<ChatWorkspace {...props} draft="原问题" />);
  fireEvent.click(screen.getByRole("button", { name: "发送消息" }));
  await waitFor(() => expect(fail).toBeDefined());
  rerender(<ChatWorkspace {...props} draft="用户后来修改的草稿" />);
  fail(new Error("创建失败"));
  await screen.findByText("创建失败");
  expect(setDraft).not.toHaveBeenCalled();
  expect((screen.getByRole("textbox", { name: "输入消息" }) as HTMLTextAreaElement).value).toBe("用户后来修改的草稿");
});
