import { useState } from "react";
import { ChatWorkspace } from "./ChatWorkspace";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { AssistantWorkspace } from "./AssistantWorkspace";
import * as transport from "./desktop/transport";

const send = vi.hoisted(() => vi.fn());
const recovery = vi.hoisted(() => vi.fn());
const model = vi.hoisted(() => ({ id: "test" }));
vi.mock("./useAssistantWorkspace", () => ({
  useAssistantWorkspace: () => ({
    state: { model_id: model.id }, messages: [], activities: {}, phase: "idle", send,
    pending: null, busy: false, loading: false, streaming: false, error: "",
    ...recovery(),
  }),
}));
vi.mock("./api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./api")>()),
  listAssistantFollowupMessages: async () => ({ items: [], next_before_id: null, next_after_id: null }),
}));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  send.mockReset();
  recovery.mockReset();
  model.id = "test";
  localStorage.removeItem("dotclaw.drafts");
});

const options = { model: "test", vision_models: ["test"], transcription_model: null, file_extensions: [".txt", ".jpeg", ".jpg", ".png", ".pdf"] };
const saved = { id: "a", revision: 1, name: "memo.txt", deleted: false, notice: "仅取第一页", turns: [{ question: "何时", answer: "周五" }] };
const file = new File(["abc"], "memo.txt");
const json = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status });
const click = (name: string) => fireEvent.click(screen.getByRole("button", { name }));
const ask = (value: string) => fireEvent.change(screen.getByLabelText("附件问题"), { target: { value } });
async function submitFile() {
  await waitFor(() => expect((screen.getByRole("button", { name: "发送附件问题" }) as HTMLButtonElement).disabled).toBe(false));
  click("发送附件问题");
}
function assistant(items = [saved], vision = ["test"]) {
  const fetchMock = vi.fn().mockResolvedValueOnce(json({ ...options, vision_models: vision })).mockResolvedValueOnce(json({ items }));
  vi.stubGlobal("fetch", fetchMock);
  render(<AssistantWorkspace active theme="light" onToggleTheme={vi.fn()} onOpenNavigation={vi.fn()}
    onFocusTask={vi.fn()} onOpenWork={vi.fn()} onOperationsCommitted={vi.fn()} />);
  return fetchMock;
}

it("助理粘贴后显式临时发送，追问重传原件与问答，引用前不写入草稿", async () => {
  const first = { ...saved, id: null, turns: [{ question: "临时问题", answer: "<img src=x> 周五" }] };
  const second = { ...first, turns: [...first.turns, { question: "几点", answer: "三点" }] };
  const fetchMock = assistant([]).mockResolvedValueOnce(json(first)).mockResolvedValueOnce(json(second));
  const draft = screen.getByLabelText("输入助理消息") as HTMLTextAreaElement;
  fireEvent.change(draft, { target: { value: "原草稿" } });
  expect(fetchMock).not.toHaveBeenCalled();
  fireEvent.paste(draft, { clipboardData: { files: [file] } });
  expect(screen.getByText("memo.txt")).toBeTruthy();
  fireEvent.click(screen.getByLabelText("临时问答"));
  ask("临时问题");
  expect(fetchMock).toHaveBeenCalledTimes(2);
  await submitFile();
  expect(await screen.findByText("<img src=x> 周五")).toBeTruthy();
  expect(screen.queryByRole("img")).toBeNull();
  const body = { expected_model: "test", temporary: true, file: { name: "memo.txt", data: "YWJj" }, question: "临时问题" };
  expect(fetchMock).toHaveBeenCalledWith("/api/v1/media/ask?owner=assistant", expect.objectContaining({
    method: "POST", cache: "no-store", redirect: "error", body: expect.any(String),
  }));
  expect(JSON.parse(fetchMock.mock.calls[2][1].body)).toEqual(body);
  ask("几点"); click("发送追问");
  await screen.findByText("三点");
  expect(JSON.parse(fetchMock.mock.calls[3][1].body)).toEqual({ ...body, question: "几点", history: first.turns });
  expect(JSON.parse(localStorage.getItem("dotclaw.drafts")!)).toEqual({ "assistant:personal:episode:new": "原草稿" });
  fireEvent.click(screen.getAllByRole("button", { name: "引用回答到普通草稿" })[1]);
  expect(draft.value).toBe("原草稿\n\n三点");
  expect(screen.queryByText("<img src=x> 周五")).toBeNull();
  expect(send).not.toHaveBeenCalled();
});

it("附件回答引用到助理草稿后，手机原轮恢复失败与重试均不发送或覆盖草稿", async () => {
  localStorage.setItem("dotclaw.drafts", JSON.stringify({ chat: "普通会话保留" }));
  const request = assistant([]).mockResolvedValueOnce(json({ ...saved, id: null }))
    .mockResolvedValueOnce(json({ error: { code: "unavailable", message: "原请求尚未恢复" } }, 503))
    .mockResolvedValueOnce(json({ phase: "active" }));
  const draft = screen.getByLabelText("输入助理消息") as HTMLTextAreaElement;
  fireEvent.paste(draft, { clipboardData: { files: [file] } });
  fireEvent.click(screen.getByLabelText("临时问答"));
  ask("何时");
  await submitFile();
  await screen.findByText("周五");
  click("引用回答到普通草稿");
  expect(draft.value).toBe("周五");
  // 电脑先保存草稿。再次打开时手机请求已经占用助理，此时禁止新建附件问答。
  cleanup();
  const refresh = vi.fn();
  recovery.mockReturnValue({
    state: { model_id: model.id, active_turn: { id: "original", run_id: "run-4", user_message_id: "m",
      can_retry_mobile: true, accepted_at: "2026-11-27T08:00:00Z", phase: "preparing", error_code: "prepare_failed" } },
    messages: [{ role: "user", id: "m", content: "手机上的原文" }], busy: true, refresh,
  });
  render(<AssistantWorkspace active theme="light" onToggleTheme={vi.fn()} onOpenNavigation={vi.fn()}
    onFocusTask={vi.fn()} onOpenWork={vi.fn()} onOperationsCommitted={vi.fn()} />);
  expect((screen.getByRole("button", { name: "附件问答" }) as HTMLButtonElement).disabled).toBe(true);
  click("继续这次请求");
  await screen.findByText("原请求尚未恢复");
  expect((screen.getByLabelText("输入助理消息") as HTMLTextAreaElement).value).toBe("周五");
  click("继续这次请求");
  await waitFor(() => expect(refresh).toHaveBeenCalledTimes(2));
  expect(screen.queryByText("原请求尚未恢复")).toBeNull();
  expect(request.mock.calls.slice(3)).toEqual(Array(2).fill([
    "/api/v1/mobile-admin/turns/original/retry-prepare",
    expect.objectContaining({ method: "POST", body: JSON.stringify({ run_id: "run-4" }) }),
  ]));
  expect(send).not.toHaveBeenCalled();
  expect(JSON.parse(localStorage.getItem("dotclaw.drafts")!)).toEqual({ chat: "普通会话保留", "assistant:personal:episode:new": "周五" });
});

it.each([["删除原件", "/file"], ["删除整组", ""]])("桌面%s必须显式确认，取消保留材料且不发送删除请求", async (action, suffix) => {
  vi.spyOn(transport, "desktopConnected").mockReturnValue(true);
  const native = vi.spyOn(window, "confirm").mockReturnValue(true);
  const fetchMock = assistant()
    .mockResolvedValueOnce(new Response(null, { status: 204 }))
    .mockResolvedValueOnce(json({ items: suffix ? [{ ...saved, deleted: true }] : [] }));
  click("附件问答");
  fireEvent.change(await screen.findByRole("combobox"), { target: { value: "a" } });
  fireEvent.click(screen.getByText("管理材料"));
  click(action);
  const cancel = screen.getByRole("button", { name: "取消" });
  expect(document.activeElement).toBe(cancel);
  expect(native).not.toHaveBeenCalled();
  expect(fetchMock).toHaveBeenCalledTimes(2);
  fireEvent.click(cancel);
  expect(screen.queryByRole("button", { name: "确认删除" })).toBeNull();
  expect(screen.getByText("周五")).toBeTruthy();
  expect(fetchMock).toHaveBeenCalledTimes(2);
  click(action);
  click("确认删除");
  await waitFor(() => expect(screen.queryByRole("button", { name: "下载原件" })).toBeNull());
  expect(fetchMock.mock.calls.filter(([, init]) => init.method === "DELETE").map(([url]) => url))
    .toEqual(["/api/v1/media/items/a" + suffix + "?owner=assistant"]);
  if (suffix) {
    await screen.findByText("原件已删除");
    expect(screen.getByText("周五")).toBeTruthy();
  } else {
    expect(screen.queryByText("周五")).toBeNull();
  }
});

it("切换历史后普通追问只带标识与版本，单删保留问答，整组删除后移出列表", async () => {
  const other = { ...saved, id: "b", name: "other.txt", turns: [{ question: "谁", answer: "小明" }] };
  const next = { ...saved, revision: 2, turns: [...saved.turns, { question: "几点", answer: "三点" }] };
  vi.spyOn(window, "confirm").mockReturnValue(true);
  const fetchMock = assistant([saved, other])
    .mockResolvedValueOnce(json({ error: { code: "missing", message: "下载失败" } }, 404)).mockResolvedValueOnce(json(next))
    .mockResolvedValueOnce(new Response(null, { status: 204 })).mockResolvedValueOnce(json({ items: [{ ...next, deleted: true }, other] }))
    .mockResolvedValueOnce(new Response(null, { status: 204 })).mockResolvedValueOnce(json({ items: [other] }));
  click("附件问答");
  const history = await screen.findByRole("combobox");
  fireEvent.change(history, { target: { value: "b" } });
  expect(screen.getByText("小明")).toBeTruthy();
  fireEvent.change(history, { target: { value: "a" } });
  expect(screen.queryByText("小明")).toBeNull();
  expect(screen.getByText("仅取第一页")).toBeTruthy();
  click("下载原件");
  await screen.findByText("下载失败");
  expect(fetchMock).toHaveBeenCalledWith("/api/v1/media/items/a/file?owner=assistant", expect.objectContaining({ cache: "no-store" }));
  ask("几点"); click("发送追问");
  await screen.findByText("三点");
  expect(JSON.parse(fetchMock.mock.calls[3][1].body)).toEqual({ id: "a", revision: 1, question: "几点", expected_model: "test", temporary: false });
  click("删除原件");
  await screen.findByText("原件已删除");
  expect(screen.queryByText("下载原件")).toBeNull();
  expect(screen.queryByLabelText("附件问题")).toBeNull();
  expect(screen.getByText("三点")).toBeTruthy();
  click("删除整组");
  await waitFor(() => expect(screen.queryByText("三点")).toBeNull());
  expect(fetchMock.mock.calls.filter(([, init]) => init.method === "DELETE").map(([url]) => url))
    .toEqual(["/api/v1/media/items/a/file?owner=assistant", "/api/v1/media/items/a?owner=assistant"]);
});

it("拒绝多份、空文件、超限和错误文件头，拖入图片预览提示视觉能力", async () => {
  const fetchMock = assistant([], ["vision"]);
  click("附件问答");
  const input = screen.getByLabelText("选择附件");
  for (const [files, message] of [
    [[file, file], "一次只能选择一份材料。"], [[new File([], "a.txt")], "请选择非空文件。"],
    [[new File([new Uint8Array(5 * 1024 * 1024 + 1)], "large.png")], "文件不能超过 5 MiB。"],
    [[new File(["abc"], "bad.png")], "文件头与图片类型不符，请重新选择。"],
  ] as const) {
    fireEvent.change(input, { target: { files } });
    await screen.findByText(message);
  }
  const png = new File([Uint8Array.from(atob("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="), (c) => c.charCodeAt(0))], "preview.png");
  fireEvent.drop(input, { dataTransfer: { files: [png] } });
  await screen.findByAltText("附件预览");
  expect(screen.getByText(/请切换至 vision/)).toBeTruthy();
  expect((screen.getByText("发送附件问题") as HTMLButtonElement).disabled).toBe(true);
  expect(fetchMock).toHaveBeenCalledTimes(2);
});

// 合成尺寸头，覆盖预览前的判定，不实际分配对应像素。
function pngHeader(width: number, height: number) {
  const bytes = new Uint8Array(33);
  bytes.set([137, 80, 78, 71, 13, 10, 26, 10, 0, 0, 0, 13, 73, 72, 68, 82]);
  const view = new DataView(bytes.buffer);
  view.setUint32(16, width);
  view.setUint32(20, height);
  return new File([bytes], "size.png");
}
function jpegHeader(width: number, height: number, marker = 0xc0) {
  return new File([new Uint8Array([
    0xff, 0xd8, 0xff, 0xe1, 0, 6, 0xff, 0xc0, 0, 0,
    0xff, marker, 0, 11, 8, height >> 8, height, width >> 8, width, 1, 1, 0x11, 0,
  ])], "size.jpeg");
}

it("缺少有效尺寸、像素或单边超限时，不渲染图片也不允许发送", async () => {
  const fetchMock = assistant([]);
  click("附件问答");
  const input = screen.getByLabelText("选择附件");
  const missing = "无法读取图片尺寸，请重新选择。";
  const large = "图片不能超过 1200 万像素，单边不能超过 16384 像素。";
  for (const [candidate, message] of [
    [new File([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])], "short.png"), missing],
    [new File([new Uint8Array([0xff, 0xd8, 0xff, 0xe1, 0, 8])], "short.jpg"), missing],
    [pngHeader(0, 32), missing], [jpegHeader(2, 0), missing],
    [pngHeader(4001, 3000), large], [jpegHeader(3000, 4001, 0xc2), large],
    [pngHeader(0x80000001, 1), large], [jpegHeader(1, 16385), large],
  ] as const) {
    fireEvent.change(input, { target: { files: [candidate] } });
    await screen.findByText(message);
    expect(screen.queryByAltText("附件预览")).toBeNull();
    expect(screen.queryByText("发送附件问题")).toBeNull();
  }
  expect(fetchMock).toHaveBeenCalledTimes(2);
});

it("拖入后可替换与清除，允许尺寸边界上的 PNG 和带元数据的渐进 JPEG", async () => {
  const fetchMock = assistant([]);
  fireEvent.drop(screen.getByLabelText("输入助理消息"), { dataTransfer: { files: [pngHeader(4000, 3000)] } });
  await screen.findByAltText("附件预览");
  fireEvent.change(screen.getByLabelText("选择附件"), { target: { files: [jpegHeader(16384, 1, 0xc2)] } });
  expect((await screen.findByAltText("附件预览")).getAttribute("src")).toMatch(/^data:image\/jpeg;base64,/);
  expect(screen.queryByText("size.png")).toBeNull();
  click("移除附件");
  expect(screen.queryByAltText("附件预览")).toBeNull();
  expect(screen.queryByText("size.jpeg")).toBeNull();
  expect(fetchMock).toHaveBeenCalledTimes(2);
});

it("模型在选取后变化仍锁定原模型，冲突不重发、不清空问题", async () => {
  const fetchMock = assistant([]).mockResolvedValueOnce(json({ error: { code: "model_conflict", message: "模型已变更" } }, 409));
  click("附件问答");
  model.id = "other";
  fireEvent.change(screen.getByLabelText("输入助理消息"), { target: { value: "原草稿" } });
  fireEvent.change(screen.getByLabelText("选择附件"), { target: { files: [file] } });
  ask("问题"); await submitFile();
  await screen.findByText("模型已变更");
  expect(JSON.parse(fetchMock.mock.calls[2][1].body).expected_model).toBe("test");
  expect(fetchMock).toHaveBeenCalledTimes(3);
  expect((screen.getByLabelText("附件问题") as HTMLTextAreaElement).value).toBe("问题");
  expect(send).not.toHaveBeenCalled();
});

function Chat({ id, setDraft }: { id?: string; setDraft: (text: string, id?: string) => void }) {
  const [created, setCreated] = useState<string>();
  const selectedId = id || created;
  const workspace = {
    selectedId, selected: selectedId ? { id: selectedId, model: "test" } : null, loading: false, isStreaming: () => false,
    view: { messages: [], phase: "idle", activitiesByRunId: {}, loading: false, error: "" },
    open: (session: { id: string }) => setCreated(session.id), upsert: vi.fn(), send,
  } as never;
  return <ChatWorkspace workspace={workspace} draft="普通草稿" setDraft={setDraft} storageFailed={false}
    theme="light" onToggleTheme={vi.fn()} onOpenNavigation={vi.fn()} />;
}

it("新会话普通附件首发绑定创建的会话，保留问答，切换后丢弃迟到追问", async () => {
  let finish!: (value: Response) => void;
  const fetchMock = vi.fn().mockResolvedValueOnce(json(options))
    .mockResolvedValueOnce(json({ models: ["test"], default_agent_id: "default", default_model: "test" }))
    .mockResolvedValueOnce(json({ id: "created", model: "test" })).mockResolvedValueOnce(json(saved))
    .mockReturnValueOnce(new Promise<Response>((resolve) => { finish = resolve; }));
  vi.stubGlobal("fetch", fetchMock);
  const setDraft = vi.fn();
  const { rerender } = render(<Chat setDraft={setDraft} />);
  fireEvent.drop(screen.getByLabelText("输入消息"), { dataTransfer: { files: [file] } });
  await submitFile();
  await screen.findByText("周五");
  expect(fetchMock.mock.calls[0][0]).toBe("/api/v1/media/options?owner=new");
  expect(fetchMock.mock.calls[3][0]).toBe("/api/v1/media/ask?owner=created");
  expect(setDraft.mock.calls).toEqual([["普通草稿", "created"], ["", "new"]]);
  ask("追问"); click("发送追问");
  rerender(<Chat id="other" setDraft={setDraft} />);
  expect(fetchMock.mock.calls[4][1].signal.aborted).toBe(true);
  await act(async () => finish(json({ ...saved, turns: [{ question: "追问", answer: "旧回答" }] })));
  expect(screen.queryByText("旧回答")).toBeNull();
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(send).not.toHaveBeenCalled();
});

it("新会话临时核对不创建会话，结束后清除", async () => {
  const fetchMock = vi.fn().mockResolvedValueOnce(json(options)).mockResolvedValueOnce(json({ ...saved, id: null }));
  vi.stubGlobal("fetch", fetchMock);
  const setDraft = vi.fn();
  render(<Chat setDraft={setDraft} />);
  fireEvent.paste(screen.getByLabelText("输入消息"), { clipboardData: { files: [file] } });
  fireEvent.click(screen.getByLabelText("临时问答"));
  await submitFile();
  await screen.findByText("周五");
  click("结束临时问答");
  expect(screen.queryByText("周五")).toBeNull();
  expect(fetchMock.mock.calls.map(([url]) => url)).toEqual(["/api/v1/media/options?owner=new", "/api/v1/media/ask?owner=new"]);
  expect(setDraft).not.toHaveBeenCalled();
});

it("拖入不支持的附件时不建会话，重新选择可继续发送", async () => {
  const fetchMock = vi.fn().mockResolvedValueOnce(json(options));
  vi.stubGlobal("fetch", fetchMock);
  render(<Chat setDraft={vi.fn()} />);
  fireEvent.drop(screen.getByLabelText("输入消息"), { dataTransfer: { files: [new File(["abc"], "未知.wav")] } });
  await screen.findByText("不支持这种附件格式，请重新选择。");
  expect(screen.queryByText("发送附件问题")).toBeNull();
  const input = screen.getByLabelText("选择附件");
  expect(input.getAttribute("accept")).toBe(options.file_extensions.join(","));
  fireEvent.change(input, { target: { files: [new File(["文本"], "备忘.TXT")] } });
  await waitFor(() => expect((screen.getByText("发送附件问题") as HTMLButtonElement).disabled).toBe(false));
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it.each([[101, 100], [3, 1]])("临时问答 %i 轮时只回传最近 %i 轮完整记录，窗口仍能回看首轮", async (count, keep) => {
  const turns = Array.from({ length: count }, (_, i) => ({ question: "问题" + i, answer: "答复" + i }));
  if (count === 3) turns[1].answer = "长".repeat(16000);
  const first = { ...saved, id: null, turns };
  const next = { ...first, turns: [...turns.slice(-keep), { question: "继续", answer: "新回复" }] };
  const fetchMock = assistant([]).mockResolvedValueOnce(json(first)).mockResolvedValueOnce(json(next));
  fireEvent.paste(screen.getByLabelText("输入助理消息"), { clipboardData: { files: [file] } });
  fireEvent.click(screen.getByLabelText("临时问答"));
  await submitFile();
  await screen.findByText("答复" + (count - 1));
  ask("继续");
  fireEvent.click(screen.getByText("发送追问"));
  await screen.findByText("新回复");
  expect(JSON.parse(fetchMock.mock.calls[3][1].body).history).toEqual(turns.slice(-keep));
  expect(screen.getByText("答复0")).toBeTruthy();
  expect(screen.getByText(new RegExp("最近 " + keep + " 轮"))).toBeTruthy();
});

it.each(["图片", "PDF", "文本"])("临时%s末轮长于接口上限时保留原文，按用户授权重读", async (kind) => {
  const sample = kind === "图片" ? pngHeader(2, 2) : kind === "PDF" ? new File(["%PDF-"], "scan.pdf") : file;
  const first = { ...saved, name: sample.name, id: null, turns: [{ question: "首问", answer: "长".repeat(65537) }] };
  const next = { ...first, turns: [{ question: "继续", answer: "重读结果" }] };
  const fetchMock = assistant([]).mockResolvedValueOnce(json(first)).mockResolvedValueOnce(json(next));
  fireEvent.paste(screen.getByLabelText("输入助理消息"), { clipboardData: { files: [sample] } });
  fireEvent.click(screen.getByLabelText("临时问答"));
  await submitFile();
  await screen.findByText("发送追问");
  ask("继续");
  if (kind !== "文本") {
    click("发送追问");
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(screen.getByRole("alert").textContent).toContain("最近一轮问答过长");
    if (kind === "图片") fireEvent.click(screen.getByLabelText("重新读图"));
    else fireEvent.change(screen.getByRole("spinbutton"), { target: { value: "2" } });
  }
  click("发送追问");
  await screen.findByText("重读结果");
  const body = JSON.parse(fetchMock.mock.calls[3][1].body);
  expect(body.history).toEqual([]);
  if (kind === "图片") expect(body.reread).toBe(true);
  if (kind === "PDF") expect(body.page).toBe(2);
  expect(screen.getByRole("note").textContent).toContain("仅依据重新读取的材料");
  expect(screen.getByText("首问").closest("article")?.querySelector("p")?.textContent?.length).toBe(65537);
});
