import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { ReadAloud, VoiceInput } from "./VoiceControls";

afterEach(() => { vi.unstubAllGlobals(); });

function devices(model: string | null = "听写 + 1") {
  const stop = vi.fn();
  const stream = { getTracks: () => [{ stop }] };
  const permission = vi.fn().mockResolvedValue(stream);
  vi.stubGlobal("navigator", { mediaDevices: { getUserMedia: permission } });
  class Recorder {
    static isTypeSupported(type: string) { return type === "audio/webm"; }
    state = "inactive";
    stream = stream;
    ondataavailable?: (event: { data: Blob }) => void;
    onstop?: () => void;
    start() { this.state = "recording"; }
    stop() {
      this.state = "inactive";
      this.ondataavailable?.({ data: new Blob(["synthetic audio"]) });
      this.onstop?.();
    }
  }
  vi.stubGlobal("MediaRecorder", Recorder);
  const request = vi.fn().mockResolvedValueOnce(new Response(JSON.stringify({ transcription_model: model })))
    .mockResolvedValueOnce(new Response(JSON.stringify({ text: "周五三点" })));
  vi.stubGlobal("fetch", request);
  const insert = vi.fn();
  const view = render(<VoiceInput active disabled={false} onInsert={insert} />);
  expect(request).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText("语音输入"));
  return { stop, stream, permission, request, insert, view };
}

it("确认录音去向、发送转写、修改并确认后才向输入框交付文字", async () => {
  const { stop, permission, request, insert } = devices();
  const start = await screen.findByText("开始录音");
  expect(screen.getByText(/听写 \+ 1/)).toBeTruthy();
  expect(permission).not.toHaveBeenCalled();
  fireEvent.click(start);
  fireEvent.click(await screen.findByText(/停止录音/));
  expect(stop).toHaveBeenCalledTimes(1);
  expect(request).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByText("发送转写"));
  const preview = await screen.findByDisplayValue("周五三点");
  expect(request.mock.calls[1][0]).toBe("/api/v1/media/transcribe?expected_model=%E5%90%AC%E5%86%99+%2B+1");
  expect(request.mock.calls[1][1]).toMatchObject({ method: "POST", body: expect.any(Blob), redirect: "error" });
  expect(insert).not.toHaveBeenCalled();
  fireEvent.change(preview, { target: { value: "周五四点" } });
  fireEvent.click(screen.getByText("确认填入，不发送"));
  expect(insert).toHaveBeenCalledWith("周五四点");
  expect(screen.queryByRole("dialog")).toBeNull();
});

it("未配置模型时不申请麦克风权限", async () => {
  const { permission } = devices(null);
  expect(await screen.findByText(/未配置语音转写模型/)).toBeTruthy();
  expect(permission).not.toHaveBeenCalled();
});

it("转写中取消会中止请求并忽略迟到的回答", async () => {
  const { request, insert } = devices();
  let finish!: (response: Response) => void;
  request.mockReset().mockReturnValueOnce(new Promise<Response>((resolve) => { finish = resolve; }));
  fireEvent.click(await screen.findByText("开始录音"));
  fireEvent.click(await screen.findByText(/停止录音/));
  fireEvent.click(screen.getByText("发送转写"));
  const signal: AbortSignal = request.mock.calls[0][1].signal;
  fireEvent.click(screen.getByText("取消"));
  expect(signal.aborted).toBe(true);
  await act(async () => finish(new Response(JSON.stringify({ text: "过期文字" }))));
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(insert).not.toHaveBeenCalled();
});

it("麦克风被拒时不提交音频", async () => {
  const { permission, request } = devices();
  permission.mockRejectedValueOnce(new DOMException("denied", "NotAllowedError"));
  fireEvent.click(await screen.findByText("开始录音"));
  expect(await screen.findByText(/未获得麦克风权限/)).toBeTruthy();
  expect(request).toHaveBeenCalledTimes(1);
});

it("离开录音中的工作区立即释放麦克风，不上传未确认的声音", async () => {
  const { view, stop, request, insert } = devices();
  fireEvent.click(await screen.findByText("开始录音"));
  await screen.findByText(/停止录音/);
  view.rerender(<VoiceInput active={false} disabled={false} onInsert={insert} />);
  expect(stop).toHaveBeenCalledTimes(1);
  expect(request).toHaveBeenCalledTimes(1);
  expect(insert).not.toHaveBeenCalled();
});

it("取消后才获得麦克风授权也会释放音轨", async () => {
  const { permission, stream, stop } = devices();
  let grant!: (value: typeof stream) => void;
  permission.mockReturnValueOnce(new Promise<typeof stream>((resolve) => { grant = resolve; }));
  fireEvent.click(await screen.findByText("开始录音"));
  fireEvent.click(screen.getByText("取消"));
  grant(stream);
  await waitFor(() => expect(stop).toHaveBeenCalledTimes(1));
});

it("朗读仅使用本机声音，跳过代码和链接，切换工作区即停止", () => {
  const voice = { localService: true, lang: "zh-CN" };
  const synth = { getVoices: () => [{ localService: false, lang: "zh-CN" }, voice],
    speak: vi.fn(), pause: vi.fn(), resume: vi.fn(), cancel: vi.fn() };
  vi.stubGlobal("speechSynthesis", synth);
  vi.stubGlobal("SpeechSynthesisUtterance", class { text: string; constructor(text: string) { this.text = text; } });
  const text = "会议安排 [详情](https://example.invalid)\n~~~\nsecret\n~~~";
  const view = render(<ReadAloud active text={text} />);
  fireEvent.click(screen.getByText("朗读"));
  expect(synth.speak.mock.calls[0][0]).toMatchObject({ voice, text: "会议安排 详情" });
  fireEvent.click(screen.getByText("暂停朗读"));
  fireEvent.click(screen.getByText("继续朗读"));
  expect(synth.pause).toHaveBeenCalledTimes(1);
  expect(synth.resume).toHaveBeenCalledTimes(1);
  view.rerender(<ReadAloud active={false} text={text} />);
  expect(synth.cancel).toHaveBeenCalledTimes(1);
});

it("普通消息朗读仅取本条渲染后的正文，排除引用定义、控件和代码", () => {
  const synth = { getVoices: () => [{ localService: true, lang: "zh-CN" }], speak: vi.fn(), cancel: vi.fn() };
  vi.stubGlobal("speechSynthesis", synth);
  vi.stubGlobal("SpeechSynthesisUtterance", class { text: string; constructor(text: string) { this.text = text; } });
  render(<article>
    <div>过程信息</div>
    <div className="message-content">
      <p>会议 <a href="https://example.invalid">详情</a></p>
      <span hidden>隐藏文字</span><button>复制</button><pre>示例代码</pre>
    </div>
    <ReadAloud active rendered text={"会议 [详情][a]\n[a]: https://example.invalid\n<!--内部备注-->"} />
  </article>);
  fireEvent.click(screen.getByText("朗读"));
  expect(synth.speak.mock.calls[0][0].text).toBe("会议 详情");
  fireEvent.click(screen.getByText("停止朗读"));
});

it("始终只有远程声音时到期提示，不把内容送给远程声音", () => {
  vi.useFakeTimers();
  try {
    const synth = Object.assign(new EventTarget(), { getVoices: () => [{ localService: false, lang: "zh-CN" }], speak: vi.fn() });
    vi.stubGlobal("speechSynthesis", synth);
    render(<ReadAloud active text="私人信息" />);
    fireEvent.click(screen.getByText("朗读"));
    expect(screen.queryByRole("alert")).toBeNull();
    act(() => { vi.advanceTimersByTime(2500); });
    expect(screen.getByRole("alert").textContent).toContain("未找到本机");
    expect(synth.speak).not.toHaveBeenCalled();
  } finally { vi.useRealTimers(); }
});

it.each(["空", "仅远程"])("首次声音列表为%s时等待本机声音加载，就绪后仅播放一次原正文", (initial) => {
  const voice = { localService: true, lang: "zh-CN" };
  const synth = Object.assign(new EventTarget(), {
    getVoices: vi.fn().mockReturnValueOnce(initial === "空" ? [] : [{ localService: false, lang: "zh-CN" }]).mockReturnValueOnce([])
      .mockReturnValueOnce([{ localService: false, lang: "zh-CN" }]).mockReturnValue([voice]),
    speak: vi.fn(), cancel: vi.fn(),
  });
  vi.stubGlobal("speechSynthesis", synth);
  vi.stubGlobal("SpeechSynthesisUtterance", class { constructor(public text: string) {} });
  render(<article><div className="message-content">实际正文</div><ReadAloud active rendered text="原文" /></article>);
  fireEvent.click(screen.getByText("朗读"));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(synth.speak).not.toHaveBeenCalled();
  act(() => { synth.dispatchEvent(new Event("voiceschanged")); synth.dispatchEvent(new Event("voiceschanged")); });
  expect(screen.queryByRole("alert")).toBeNull();
  expect(synth.speak).not.toHaveBeenCalled();
  act(() => { synth.dispatchEvent(new Event("voiceschanged")); synth.dispatchEvent(new Event("voiceschanged")); });
  expect(synth.speak).toHaveBeenCalledTimes(1);
  expect(synth.speak.mock.calls[0][0]).toMatchObject({ voice, text: "实际正文" });
  fireEvent.click(screen.getByText("停止朗读"));
});

it("等待声音时可取消，切换会话或超时后也不会迟到播放", () => {
  vi.useFakeTimers();
  try {
    const synth = Object.assign(new EventTarget(), { getVoices: vi.fn().mockReturnValue([]), speak: vi.fn() });
    vi.stubGlobal("speechSynthesis", synth);
    const view = render(<ReadAloud active text="旧回答" />);
    fireEvent.click(screen.getByText("朗读"));
    fireEvent.click(screen.getByText("取消朗读"));
    fireEvent.click(screen.getByText("朗读"));
    view.rerender(<ReadAloud active text="新回答" />);
    act(() => { vi.runOnlyPendingTimers(); });
    expect(screen.queryByRole("alert")).toBeNull();
    fireEvent.click(screen.getByText("朗读"));
    act(() => { vi.runOnlyPendingTimers(); });
    expect(screen.getByRole("alert").textContent).toContain("未找到本机");
    synth.getVoices.mockReturnValue([{ localService: true, lang: "zh-CN" }]);
    act(() => { synth.dispatchEvent(new Event("voiceschanged")); });
    expect(synth.speak).not.toHaveBeenCalled();
  } finally { vi.useRealTimers(); }
});
