import { useEffect, useRef, useState } from "react";
import { ApiError, mediaOptions, transcribeMedia } from "./api";
import { Dialog } from "./Dialog";
import { Mic, Volume2 } from "lucide-react";
import { desktopConnected, displayModel } from "./desktop/transport";
import "./voice-controls.css";

type VoiceProps = { active: boolean; disabled: boolean; onInsert: (text: string) => void };
type Stage = "loading" | "ready" | "permission" | "recording" | "recorded" | "transcribing" | "editing" | "error";
const audioTypes = ["audio/webm", "audio/ogg", "audio/mp4"];
const maxBytes = 10 * 1024 * 1024;

/** 对话切换、关闭或外部开始运行时直接卸载，录音和未确认转写不进入草稿。 */
export function VoiceInput({ active, disabled, onInsert }: VoiceProps) {
  const [open, setOpen] = useState(false);
  useEffect(() => { if (!active || disabled) setOpen(false); }, [active, disabled]);
  return <>
    <button type="button" title="语音输入" aria-label="语音输入" disabled={disabled || !active} onClick={() => setOpen(true)}>{desktopConnected() ? <Mic /> : "语音输入"}</button>
    {open && active && !disabled && <RecordingDialog onInsert={onInsert} onClose={() => setOpen(false)} />}
  </>;
}

function RecordingDialog({ onInsert, onClose }: Pick<VoiceProps, "onInsert"> & { onClose: () => void }) {
  const [stage, setStage] = useState<Stage>("loading");
  const [model, setModel] = useState("");
  const [audio, setAudio] = useState<Blob | null>(null);
  const [text, setText] = useState("");
  const [error, setError] = useState("");
  const recorder = useRef<MediaRecorder | null>(null);
  const request = useRef<AbortController | null>(null);
  const timer = useRef<number | undefined>(undefined);

  function fail(message: string) {
    setError(message);
    setStage("error");
  }

  function release() {
    window.clearTimeout(timer.current);
    const current = recorder.current;
    if (!current) return;
    recorder.current = null;
    current.onstop = current.ondataavailable = current.onerror = null;
    if (current.state !== "inactive") current.stop();
    current.stream.getTracks().forEach((track) => track.stop());
  }

  useEffect(() => {
    const controller = new AbortController();
    request.current = controller;
    async function load() {
      if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === "undefined"
          || !audioTypes.some((type) => MediaRecorder.isTypeSupported(type))) {
        fail("当前环境无法录音，请在支持录音的安全页面使用。");
        return;
      }
      try {
        const { transcription_model: name } = await mediaOptions("new", controller.signal);
        if (controller.signal.aborted) return;
        if (!name) { fail("未配置语音转写模型，仍可使用文字输入。"); return; }
        setModel(name);
        setStage("ready");
      } catch (reason) {
        if (!controller.signal.aborted) fail(reason instanceof ApiError ? reason.message : "无法读取转写配置，请检查连接。");
      }
    }
    void load();
    return () => { controller.abort(); release(); };
  }, []);

  async function start() {
    setStage("permission");
    const type = audioTypes.find((value) => MediaRecorder.isTypeSupported(value))!;
    let stream: MediaStream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch (reason) {
      fail(reason instanceof DOMException && reason.name === "NotAllowedError"
        ? "未获得麦克风权限，请允许访问后重试。" : "无法打开麦克风，请检查设备。");
      return;
    }
    if (request.current?.signal.aborted) {
      stream.getTracks().forEach((track) => track.stop());
      return;
    }
    try {
      const current = new MediaRecorder(stream, { mimeType: type });
      recorder.current = current;
      const chunks: Blob[] = [];
      let size = 0;
      current.ondataavailable = ({ data }) => {
        size += data.size;
        if (size > maxBytes) {
          release();
          fail("录音超过 10 MiB，请缩短后重录。");
        } else chunks.push(data);
      };
      current.onerror = () => { release(); fail("录音中断，请检查麦克风。"); };
      current.onstop = () => {
        release();
        if (!size) { fail("未录到声音，请重新录制。"); return; }
        setAudio(new Blob(chunks, { type }));
        setStage("recorded");
      };
      current.start(1000);
      timer.current = window.setTimeout(() => { if (current.state === "recording") current.stop(); }, 120000);
      setStage("recording");
    } catch {
      if (recorder.current) release();
      else stream.getTracks().forEach((track) => track.stop());
      fail("当前设备无法使用所选录音格式。");
    }
  }

  async function transcribe(recording: Blob) {
    setAudio(null);
    setStage("transcribing");
    const signal = request.current!.signal;
    try {
      const result = await transcribeMedia(recording, model, signal);
      if (signal.aborted) return;
      if (!result.text?.trim()) { fail("没有识别出文字，请重新录制。"); return; }
      setText(result.text);
      setStage("editing");
    } catch (reason) {
      if (!signal.aborted) fail(reason instanceof ApiError ? reason.message : "转写请求失败，请检查连接后重录。");
    }
  }

  return <Dialog title="语音输入" className="voice-dialog" onClose={onClose}>
    {stage === "loading" && <p role="status">正在检查转写服务…</p>}
    {stage === "error" && <p role="alert">{error}</p>}
    {model && stage !== "editing" && stage !== "error" &&
      <p>录音最多 2 分钟。点击「发送转写」才会把音频发送给 {displayModel(model)}，本应用不保存录音。</p>}
    {stage === "ready" && <button className="voice-primary" type="button" onClick={() => void start()}>开始录音</button>}
    {stage === "permission" && <p role="status">等待麦克风授权…</p>}
    {stage === "recording" && <button className="voice-stop" type="button" onClick={() => {
      if (recorder.current?.state === "recording") recorder.current.stop();
    }}>正在录音 · 停止录音</button>}
    {stage === "recorded" && audio && <button className="voice-primary" type="button" onClick={() => void transcribe(audio)}>发送转写</button>}
    {stage === "transcribing" && <p role="status">正在转写，关闭可停止等待。</p>}
    {stage === "editing" && <>
      <label>核对转写文字<textarea rows={5} value={text} onChange={(event) => setText(event.target.value)} /></label>
      <button className="voice-primary" type="button" disabled={!text.trim()} onClick={() => {
        onInsert(text.trim());
        onClose();
      }}>确认填入，不发送</button>
    </>}
    {["recorded", "editing"].includes(stage) && <button type="button" onClick={() => {
      setText(""); setAudio(null); setStage("ready");
    }}>重新录制</button>}
    <button type="button" onClick={onClose}>取消</button>
  </Dialog>;
}

// 浏览器的播放队列由整页共享，同一时刻只允许一条回复拥有控制权。
let stopCurrent: (() => void) | undefined;

/** 仅朗读用户点击的最终正文，不将内容交给远程合成服务。 */
export function ReadAloud({ active, text, rendered = false }: { active: boolean; text: string; rendered?: boolean }) {
  const [state, setState] = useState<"idle" | "loading" | "playing" | "paused">("idle");
  const [error, setError] = useState("");
  const ownStop = useRef<(() => void) | undefined>(undefined);
  useEffect(() => () => ownStop.current?.(), [active, text]);

  function play(button: HTMLButtonElement) {
    setError("");
    let source = text;
    if (rendered) {
      // 从本条回复的正文取字，不回退到可能包含隐藏内容的 Markdown 源码。
      const content = button.closest("article")?.querySelector(".message-content");
      const visible: string[] = [];
      if (content) {
        const walker = document.createTreeWalker(content, NodeFilter.SHOW_TEXT);
        while (walker.nextNode()) {
          const node = walker.currentNode;
          if (node.parentElement?.closest("pre, code, button, dialog, [hidden], [aria-hidden=true], .code-block, .katex, .sr-only")) continue;
          if (node.textContent?.trim()) visible.push(node.textContent.trim());
        }
      }
      source = visible.join(" ");
    }
    const body = source.replace(/```[\s\S]*?(?:```|$)|~~~[\s\S]*?(?:~~~|$)/g, "")
      .replace(/!?\[([^\]]*)\]\([^)]+\)/g, "$1").replace(/https?:\/\/\S+/g, "").trim();
    if (!body) { setError("没有可朗读的正文。"); return; }
    const synth = window.speechSynthesis;
    const voices = synth?.getVoices();
    if (!synth || voices.some((voice) => voice.localService)) { speak(body, voices || []); return; }

    // 首次查询可能为空或只有远程声音。只等待本次点击，切换对话或取消后不补播。
    stopCurrent?.();
    function cancel() {
      window.clearTimeout(timer);
      synth.removeEventListener("voiceschanged", ready);
      ownStop.current = stopCurrent = undefined;
      setState("idle");
    }
    function ready(event?: Event) {
      const loaded = synth.getVoices();
      // 有些浏览器先公布远程声音，再公布本机声音。到期时才报告缺少本机声音。
      if (event && !loaded.some((voice) => voice.localService)) return;
      cancel();
      speak(body, loaded);
    }
    const timer = window.setTimeout(ready, 2500);
    ownStop.current = stopCurrent = cancel;
    synth.addEventListener("voiceschanged", ready);
    setState("loading");
  }

  function speak(body: string, voices: SpeechSynthesisVoice[]) {
    const local = voices.filter((voice) => voice.localService);
    const voice = local.find((item) => /^zh/i.test(item.lang)) || local[0];
    if (!voice) { setError("未找到本机朗读声音，请检查系统语音设置。"); return; }
    stopCurrent?.();
    const synth = window.speechSynthesis;
    const speech = new SpeechSynthesisUtterance(body);
    speech.voice = voice;
    speech.lang = voice.lang;
    function finish() {
      if (stopCurrent !== stop) return;
      stopCurrent = ownStop.current = undefined;
      setState("idle");
    }
    function stop() {
      finish();
      synth.cancel();
      if (synth.paused) synth.resume();
    }
    ownStop.current = stopCurrent = stop;
    speech.onend = finish;
    speech.onerror = () => {
      if (stopCurrent === stop) { finish(); setError("本机朗读失败，请稍后重试。"); }
    };
    setState("playing");
    synth.speak(speech);
  }

  return <>
    {state === "idle" ? <button type="button" title="朗读" aria-label="朗读" disabled={!active} onClick={(event) => play(event.currentTarget)}>{desktopConnected() && rendered ? <Volume2 /> : "朗读"}</button> : state === "loading" ? <>
      <span role="status">正在加载本机声音…</span>
      <button type="button" onClick={() => ownStop.current?.()}>取消朗读</button>
    </> : <>
      <button type="button" onClick={() => {
        if (state === "paused") { window.speechSynthesis.resume(); setState("playing"); }
        else { window.speechSynthesis.pause(); setState("paused"); }
      }}>{state === "paused" ? "继续朗读" : "暂停朗读"}</button>
      <button type="button" data-reading onClick={() => ownStop.current?.()}>停止朗读</button>
    </>}
    {error && <span role="alert">{error}</span>}
  </>;
}
