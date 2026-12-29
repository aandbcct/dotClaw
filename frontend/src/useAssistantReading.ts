import { useLayoutEffect, useRef, useState } from "react";
import { getAssistantFollowupMessage, readAssistantHistory } from "./api";
import { scopedKey } from "./desktop/transport";
import { followupTitle } from "./AssistantFollowupMessage";
import type { AssistantHistoryTarget } from "./types";

type Reply = { notificationId: number; title: string; body: string };
type Reference = { target: AssistantHistoryTarget; title: string };
type Reading = { expanded?: string[]; reply?: number; target?: AssistantHistoryTarget };

export function useAssistantReading(id: string | null, active: boolean, revision: number, migrateFrom?: string, selectedTopic?: string | null) {
  const key = id && scopedKey("dotclaw.reading." + id);
  const [error, setError] = useState("");
  const [expanded, setExpanded] = useState<string[]>([]);
  const [reply, setReply] = useState<Reply | null>(null);
  const [reference, setReference] = useState<Reference | null>(null);
  const [loaded, setLoaded] = useState<string | null>(null);
  const token = useRef(0);
  const previous = useRef<string | null>(null);
  useLayoutEffect(() => {
    const n = ++token.current;
    setLoaded(null);
    if (previous.current) {
      setReply(null);
      setReference(null);
    }
    previous.current = key;
    setExpanded([]);
    if (!key || !active) return;
    let saved: Reading;
    try {
      const data = localStorage.getItem(key) ?? (migrateFrom && localStorage.getItem(scopedKey("dotclaw.reading." + migrateFrom)));
      saved = JSON.parse(data || "{}");
      if (selectedTopic) saved.target = { kind: "topic", id: selectedTopic };
    } catch {
      setError("读取位置或引用失败，未覆盖原记录");
      return;
    }
    setError("");
    setExpanded(saved.expanded || []);
    void (async () => {
      try {
        if (saved.reply) {
          const item = await getAssistantFollowupMessage(saved.reply);
          if (n !== token.current) return;
          if (item.can_reply ?? item.task_refs.length > 0) setReply({ notificationId: item.id, title: followupTitle(item), body: item.body });
          else setError("引用已失效，保留原草稿");
        }
        if (saved.target) {
          const history = await readAssistantHistory(saved.target);
          if (n !== token.current) return;
          setReference({ target: history.target, title: history.records[0]?.text.slice(0, 60) || "原讨论" });
        }
        if (n === token.current) setLoaded(key);
      } catch (e) {
        if (n !== token.current) return;
        setError("无法核实原引用，保留原草稿");
        if (e instanceof Error && "status" in e && [403, 404, 409].includes(Number(e.status))) setLoaded(key);
      }
    })();
    return () => { token.current++; };
  }, [key, active, revision, migrateFrom, selectedTopic]);
  useLayoutEffect(() => {
    if (!key || !active || loaded !== key) return;
    try {
      localStorage.setItem(key, JSON.stringify({ expanded, reply: reply?.notificationId, target: reference?.target }));
    } catch { setError("阅读位置和引用尚未保存，请保持页面打开"); }
  }, [key, active, loaded, expanded, reply, reference]);
  return { error, expanded, setExpanded, reply, setReply, reference, setReference, ready: !key || loaded === key };
}
