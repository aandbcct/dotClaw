import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { AssistantWorkspace } from "./AssistantWorkspace";

const send = vi.hoisted(() => vi.fn());
const model = vi.hoisted(() => ({ id: "test" }));
vi.mock("./useAssistantWorkspace", () => ({
  useAssistantWorkspace: () => ({
    state: { model_id: model.id }, messages: [], activities: {}, phase: "idle", send,
    pending: null, busy: false, loading: false, streaming: false, error: "",
  }),
}));
vi.mock("./api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./api")>()),
  listAssistantFollowupMessages: async () => ({ items: [], next_before_id: null, next_after_id: null }),
}));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  send.mockReset();
  model.id = "test";
  localStorage.removeItem("dotclaw.drafts");
});

function openAssistant() {
  render(<AssistantWorkspace active theme="light" onToggleTheme={vi.fn()} onOpenNavigation={vi.fn()}
    onFocusTask={vi.fn()} onOpenWork={vi.fn()} onOperationsCommitted={vi.fn()} />);
  fireEvent.click(screen.getByRole("button", { name: "选图并发送核对" }));
  return screen.getByLabelText("选择核对截图") as HTMLInputElement;
}

function image(bytes: number[], type = "image/png") {
  const file = new File([new Uint8Array(bytes)], "private.png", { type });
  // 测试环境的 Blob 未实现 arrayBuffer。
  vi.spyOn(file, "slice").mockReturnValue({ arrayBuffer: async () => new Uint8Array(bytes).buffer } as Blob);
  return file;
}

it("仅发送图片，保留文字草稿，核对结果按纯文本展示且不进入缓存", async () => {
  const text = "<img src=x> 时间不清，请确认几点？";
  const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ text })));
  vi.stubGlobal("fetch", fetchMock);
  const input = openAssistant();
  const draft = screen.getByLabelText("输入助理消息") as HTMLTextAreaElement;
  fireEvent.change(draft, { target: { value: "保留这条草稿" } });
  const file = image([137, 80, 78, 71, 13, 10, 26, 10]);
  fireEvent.change(input, { target: { files: [file] } });
  const conversation = screen.getByRole("region", { name: "助理对话内容" });
  expect(await within(conversation).findByText(text)).toBeTruthy();
  expect(conversation.querySelector("img")).toBeNull();
  expect(fetchMock).toHaveBeenCalledTimes(1);
  expect(fetchMock).toHaveBeenCalledWith("/api/v1/assistant/screenshot?expected_model=test", {
    method: "POST", body: file, headers: { "Content-Type": "image/png" }, cache: "no-store", redirect: "error",
  });
  expect(draft.value).toBe("保留这条草稿");
  expect(JSON.parse(localStorage.getItem("dotclaw.drafts")!)).toEqual({ "assistant:personal": "保留这条草稿" });
  expect(send).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "关闭核对结果" }));
  expect(screen.queryByText(text)).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "发送消息" }));
  expect(send).toHaveBeenCalledWith("保留这条草稿", undefined, undefined, expect.any(Function));
});

it("核对中禁止按钮和回车提交，收到文本接受事件后才清除核对结果", async () => {
  let finish!: (response: Response) => void;
  const response = new Promise<Response>((resolve) => { finish = resolve; });
  vi.stubGlobal("fetch", vi.fn().mockReturnValue(response));
  const input = openAssistant();
  const draft = screen.getByLabelText("输入助理消息");
  fireEvent.change(draft, { target: { value: "下一条文字" } });
  fireEvent.change(input, { target: { files: [image([255, 216, 255], "image/jpeg")] } });
  const button = screen.getByRole("button", { name: "发送消息" }) as HTMLButtonElement;
  expect(button.disabled).toBe(true);
  fireEvent.click(button);
  fireEvent.keyDown(draft, { key: "Enter" });
  expect(send).not.toHaveBeenCalled();
  finish(new Response(JSON.stringify({ text: "三点开会" })));
  expect(await screen.findByText("三点开会")).toBeTruthy();
  fireEvent.click(button);
  expect(send).toHaveBeenCalledTimes(1);
  expect(screen.getByText("三点开会")).toBeTruthy();
  act(() => { send.mock.calls[0][3](); });
  expect(screen.queryByText("三点开会")).toBeNull();
});

it("选图期间模型切换仍携带打开选择器时的标识，冲突后不重发", async () => {
  model.id = "old +/模型";
  const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({
    error: { code: "model_conflict", message: "模型已变化，截图未转发" },
  }), { status: 409 }));
  vi.stubGlobal("fetch", fetchMock);
  const input = openAssistant();
  model.id = "new";
  fireEvent.change(screen.getByLabelText("输入助理消息"), { target: { value: "保留草稿" } });
  expect(screen.getByRole("button", { name: /new/ })).toBeTruthy();
  fireEvent.change(input, { target: { files: [image([255, 216, 255], "image/jpeg")] } });
  expect(await screen.findByText("模型已变化，截图未转发")).toBeTruthy();
  expect(fetchMock).toHaveBeenCalledTimes(1);
  expect(fetchMock.mock.calls[0][0]).toBe("/api/v1/assistant/screenshot?expected_model=old+%2B%2F%E6%A8%A1%E5%9E%8B");
  expect(send).not.toHaveBeenCalled();
});

it("多图、空文件、超限、类型与文件头不符都在本地拒绝", async () => {
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  const input = openAssistant();
  const bad = image([255, 216, 255]);
  for (const files of [[bad, bad], [image([])], [image([1], "image/gif")]]) {
    fireEvent.change(input, { target: { files } });
    expect(await screen.findByText("请选择一张非空 PNG 或 JPEG 截图。")).toBeTruthy();
  }
  const large = new File([new Uint8Array(5 * 1024 * 1024 + 1)], "large.png", { type: "image/png" });
  fireEvent.change(input, { target: { files: [large] } });
  expect(await screen.findByText("截图不能超过 5 MiB。")).toBeTruthy();
  fireEvent.change(input, { target: { files: [bad] } });
  expect(await screen.findByText("文件头与图片类型不符，请重新选择截图。")).toBeTruthy();
  expect(fetchMock).not.toHaveBeenCalled();
  expect(send).not.toHaveBeenCalled();
});

it("拒图错误可见，同一张 JPEG 可重新选择，不转为文字执行", async () => {
  const fetchMock = vi.fn()
    .mockResolvedValueOnce(new Response(JSON.stringify({ error: { code: "image_rejected", message: "模型拒绝截图" } }), { status: 502 }))
    .mockResolvedValueOnce(new Response(JSON.stringify({ text: "下午三点开会" })));
  vi.stubGlobal("fetch", fetchMock);
  const input = openAssistant();
  const file = image([255, 216, 255], "image/jpeg");
  fireEvent.change(input, { target: { files: [file] } });
  expect(await screen.findByText("模型拒绝截图")).toBeTruthy();
  fireEvent.change(input, { target: { files: [file] } });
  expect(await screen.findByText("下午三点开会")).toBeTruthy();
  expect(fetchMock).toHaveBeenCalledTimes(2);
  expect(send).not.toHaveBeenCalled();
});
