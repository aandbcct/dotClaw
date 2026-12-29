import { useEffect, useRef, useState } from "react";
import { scopedKey } from "./desktop/transport";

const DRAFTS_KEY = "dotclaw.drafts";

function readDrafts(): Record<string, string> | null {
  try {
    const value: unknown = JSON.parse(localStorage.getItem(scopedKey(DRAFTS_KEY)) || "{}");
    if (typeof value !== "object" || value === null || Array.isArray(value)) return {};
    return Object.fromEntries(Object.entries(value).filter((entry) => typeof entry[1] === "string"));
  } catch (error) {
    // 损坏的旧格式可以重建，存储暂时不可读时不能用空表覆盖其他会话。
    return error instanceof SyntaxError ? {} : null;
  }
}

/** 草稿按会话隔离，切换会话时不通过异步加载覆盖当前输入。 */
export function useDraft(sessionId: string | undefined, migrateFrom?: string) {
  const [drafts, setDrafts] = useState(readDrafts);
  const [storageFailed, setStorageFailed] = useState(drafts === null);
  const changed = useRef(new Set<string>());
  useEffect(() => {
    if (!drafts || !changed.current.size) return;
    // 聊天与助理同时挂载，合并本次变动的键，写入失败时保留待保存的变动。
    const saved = readDrafts();
    if (!saved) { setStorageFailed(true); return; }
    for (const id of changed.current) {
      if (drafts[id]) saved[id] = drafts[id];
      else delete saved[id];
    }
    try {
      localStorage.setItem(scopedKey(DRAFTS_KEY), JSON.stringify(saved));
      changed.current.clear();
      setStorageFailed(false);
    } catch {
      setStorageFailed(true);
    }
  }, [drafts]);

  function setDraft(value: string, targetId = sessionId || "new"): void {
    changed.current.add(targetId);
    setDrafts((current) => {
      const next = { ...current };
      if (value) next[targetId] = value;
      else delete next[targetId];
      return next;
    });
  }

  useEffect(() => {
    if (sessionId && migrateFrom && drafts?.[migrateFrom] && !drafts[sessionId]) {
      setDraft(drafts[migrateFrom], sessionId);
      setDraft("", migrateFrom);
    }
  }, [sessionId, migrateFrom]);
  return { draft: drafts?.[sessionId || "new"] || "", setDraft, storageFailed,
    legacy: sessionId?.startsWith("assistant:personal:") ? drafts?.["assistant:personal"] : undefined };

}
