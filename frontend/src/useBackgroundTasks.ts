import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, listWork } from "./api";
import type { WorkFilter, WorkPage } from "./types";

type PageReader<T> = (cursor: string | undefined, signal: AbortSignal) => Promise<WorkPage<T>>;

/** 每次筛选独享游标。刷新时重读已经展开的页，翻页期间不插入轮询。 */
export function useWorkPages<T extends { id: string }>(read: PageReader<T>, active = true, poll = false) {
  const [items, setItems] = useState<T[]>([]);
  const [next, setNext] = useState<string | null>(null);
  const [pending, setPending] = useState<"refresh" | "more" | null>("refresh");
  const [error, setError] = useState("");
  const request = useRef<AbortController | null>(null);
  const depth = useRef(1);
  const previousRead = useRef(read);
  const load = useCallback(async (cursor?: string) => {
    if (request.current) return;
    const controller = new AbortController();
    request.current = controller;
    setPending(cursor ? "more" : "refresh");
    try {
      let after = cursor;
      const rows: T[] = [];
      for (let i = 0; i < (cursor ? 1 : depth.current); i++) {
        const page = await read(after, controller.signal);
        if (controller.signal.aborted) return;
        rows.push(...page.items);
        after = page.next_cursor ?? undefined;
        if (!after) break;
      }
      if (cursor) depth.current++;
      setItems((old) => {
        const merged = new Map<string, T>();
        for (const item of cursor ? [...old, ...rows] : rows) {
          const kind = "group_kind" in item ? item.group_kind : "kind" in item ? item.kind : "";
          merged.set(`${kind}:${item.id}`, item);
        }
        return Array.from(merged.values());
      });
      setNext(after ?? null);
      setError("");
    } catch (reason) {
      if (controller.signal.aborted) return;
      if (reason instanceof ApiError && (reason.status === 401 || reason.status === 403)) {
        setItems([]); setNext(null);
      }
      setError(reason instanceof Error ? reason.message : "读取工作记录失败");
    } finally {
      if (request.current === controller) { request.current = null; setPending(null); }
    }
  }, [read]);
  useEffect(() => {
    // 标签重新显示会重放副作用，只有查询发生变化才重置分页。
    if (previousRead.current === read) return;
    previousRead.current = read;
    depth.current = 1;
    setItems([]); setNext(null); setError("");
  }, [read]);
  useEffect(() => {
    if (!active) return;
    const refresh = () => void load();
    refresh();
    const timer = poll ? window.setInterval(refresh, 5000) : undefined;
    window.addEventListener("focus", refresh);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener("focus", refresh);
      request.current?.abort();
      request.current = null;
    };
  }, [active, load, poll]);
  return { items, next, pending, error, refresh: () => load(), loadMore: () => next && load(next) };
}

export function useBackgroundTasks(active: boolean, filter: WorkFilter) {
  const read = useCallback((cursor: string | undefined, signal: AbortSignal) =>
    listWork(filter, cursor, signal), [filter]);
  return useWorkPages(read, active, true);
}
