import { useCallback, useEffect, useRef, useState } from "react";
import { listBackgroundJobs } from "./api";
import type { BackgroundJobListItem, BackgroundLifecycle } from "./types";

export function useBackgroundTasks(active: boolean, taskId?: string | null) {
  const [jobs, setJobs] = useState<BackgroundJobListItem[]>([]);
  const [nextBeforeId, setNextBeforeId] = useState<string | null>(null);
  const [lifecycle, setLifecycle] = useState<BackgroundLifecycle | "all">("all");
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState("");
  const request = useRef<AbortController | null>(null);
  const loadingMoreRef = useRef(false);
  const pagesLoaded = useRef(1);

  const load = useCallback(async () => {
    if (loadingMoreRef.current) return;
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setLoading(true); setLoadingMore(false);
    try {
      const items: BackgroundJobListItem[] = [];
      let cursor: string | undefined;
      let nextCursor: string | null = null;
      for (let pageIndex = 0; pageIndex < pagesLoaded.current; pageIndex += 1) {
        const page = await listBackgroundJobs({ lifecycle: lifecycle === "all" ? undefined : lifecycle, task_id: taskId || undefined, before_id: cursor, limit: 30 }, controller.signal);
        if (controller.signal.aborted) return;
        for (const item of page.items) if (!items.some((entry) => entry.id === item.id)) items.push(item);
        nextCursor = page.next_before_id;
        if (!nextCursor) break;
        cursor = nextCursor;
      }
      if (request.current !== controller) return;
      setJobs(items);
      setNextBeforeId(nextCursor);
      setError("");
    } catch (reason) {
      if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : "读取后台任务失败");
    } finally {
      if (request.current === controller) {
        request.current = null;
        setLoading(false);
      }
    }
  }, [lifecycle, taskId]);

  useEffect(() => {
    if (!active) return;
    pagesLoaded.current = 1;
    const refresh = () => void load();
    void refresh();
    const timer = window.setInterval(refresh, 5000);
    const onFocus = () => void refresh();
    window.addEventListener("focus", onFocus);
    return () => { window.clearInterval(timer); window.removeEventListener("focus", onFocus); request.current?.abort(); loadingMoreRef.current = false; };
  }, [active, load]);

  const loadMore = useCallback(async () => {
    if (!nextBeforeId || loadingMore) return;
    const cursor = nextBeforeId;
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    loadingMoreRef.current = true;
    setLoadingMore(true);
    try {
      const page = await listBackgroundJobs({ lifecycle: lifecycle === "all" ? undefined : lifecycle, task_id: taskId || undefined, before_id: cursor, limit: 30 }, controller.signal);
      if (controller.signal.aborted || request.current !== controller) return;
      setJobs((current) => [...current, ...page.items.filter((item) => !current.some((entry) => entry.id === item.id))]);
      pagesLoaded.current += 1;
      setNextBeforeId(page.next_before_id);
      setError("");
    } catch (reason) {
      if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : "读取更早后台任务失败");
    } finally {
      if (request.current === controller) { request.current = null; loadingMoreRef.current = false; setLoadingMore(false); }
    }
  }, [lifecycle, loadingMore, nextBeforeId, taskId]);

  return { jobs, loading, loadingMore, error, lifecycle, setLifecycle, nextBeforeId, refresh: () => load(), loadMore };
}
