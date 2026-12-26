import { useEffect, useRef, useState } from "react";
import { ApiError, requestJson } from "./api";
import { Dialog } from "./Dialog";

const endpoint = "/api/v1/connectors/google/confirmation";

type Choice = { value: string; label: string };
type Pending = {
  id: string;
  service: string;
  tool: string;
  title: string;
  message: string;
  choices: Choice[];
};

export function GoogleConfirmation() {
  const [pending, setPending] = useState<Pending | null>(null);
  const [offline, setOffline] = useState(false);
  const [sending, setSending] = useState(false);
  const [unknown, setUnknown] = useState(false);
  const submission = useRef<AbortController | null>(null);

  useEffect(() => () => submission.current?.abort(), []);

  useEffect(() => {
    if (sending || unknown) return;
    const controller = new AbortController();
    const signal = controller.signal;
    let timer: number;
    async function poll() {
      let delay = 2000;
      try {
        const result = await requestJson<{ pending: Pending | null; enabled?: boolean }>(endpoint, { signal, cache: "no-store" });
        if (signal.aborted) return;
        if (result.enabled === false) delay = 15000;
        setPending(result.pending);
        setOffline(false);
      } catch (reason) {
        if (signal.aborted) return;
        if (!(reason instanceof ApiError || reason instanceof TypeError || reason instanceof SyntaxError)) throw reason;
        setPending(null);
        setOffline(true);
      }
      // 上一次读取结束后才安排下次读取，提交期间暂停轮询。
      timer = window.setTimeout(poll, delay);
    }
    void poll();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [sending, unknown]);

  async function decide(choice: string) {
    if (!pending || submission.current) return;
    const controller = new AbortController();
    submission.current = controller;
    setSending(true);
    try {
      await requestJson<{ ok: true }>(endpoint, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ id: pending.id, choice }), signal: controller.signal,
      });
    } catch (reason) {
      if (controller.signal.aborted) return;
      if (!(reason instanceof ApiError || reason instanceof TypeError || reason instanceof SyntaxError)) throw reason;
      setUnknown(true);
    } finally {
      submission.current = null;
      if (!controller.signal.aborted) {
        setPending(null);
        setSending(false);
      }
    }
  }

  if (unknown) return <Dialog title="Google 确认结果未知" onClose={() => setUnknown(false)}>
    <p role="alert">请求可能已过期或连接中断。请核对执行结果，系统不会自动重新提交。</p>
    <div className="dialog-actions">
      <button type="button" className="secondary-button" data-initial-focus onClick={() => setUnknown(false)}>关闭</button>
    </div>
  </Dialog>;
  if (offline) return <p role="alert" className="settings-error">无法读取 Google 确认请求，正在重新连接。</p>;
  return pending && <ConfirmationPrompt key={pending.id} pending={pending} sending={sending} decide={decide} />;
}

function ConfirmationPrompt({ pending, sending, decide }: {
  pending: Pending; sending: boolean; decide: (choice: string) => void;
}) {
  const [selection, setSelection] = useState("");
  const selected = pending.choices.find((choice) => choice.value === selection);
  const cancel = () => decide("cancel");
  const hasDenial = pending.choices.some((choice) => choice.value === "DENY_ONCE");
  return <Dialog key={selected ? "persistent" : "initial"} title="Google 操作确认" onClose={cancel}>
    {/* 上游内容只作为纯文本显示，保留换行，不解析链接、图片或 HTML。 */}
    <div style={{ overflowWrap: "anywhere", whiteSpace: "pre-wrap" }}>
      <p className="muted">{pending.service} · {pending.tool}</p>
      <strong>{pending.title}</strong>
      <p>{pending.message}</p>
      {selected && <p role="alert">持久授权「{selected.label}」将允许本次操作，并让 Google 保存规则。今后同一助理匹配该范围的操作可能无需再次确认。</p>}
    </div>
    <div className="dialog-actions" style={{ overflowWrap: "anywhere" }}>
      <button type="button" className="secondary-button" disabled={sending}
        data-initial-focus={selected || !hasDenial ? true : undefined} onClick={cancel}>取消</button>
      {selected ? <button type="button" className="primary-button" disabled={sending}
        onClick={() => decide(selected.value)}>确认持久授权</button>
        : pending.choices.map(({ value, label }) => {
          const persistent = value.endsWith("_ALWAYS");
          return <button key={value} type="button" className="secondary-button" disabled={sending}
            data-initial-focus={value === "DENY_ONCE" ? true : undefined}
            onClick={() => persistent ? setSelection(value) : decide(value)}>
            {persistent && "持久授权 · "}{label}
          </button>;
        })}
    </div>
    {sending && <p role="status">正在提交…</p>}
  </Dialog>;
}
