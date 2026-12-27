import { createContext, useContext, useEffect, useState } from "react";
import { OperationsError, operationsGet, type OperationsPage, type OperationsPath, type OpenTarget } from "./operationsApi";
import { addDaysToDateInput, dateTimeToRfc3339 } from "./reminderTime";

export interface OperationsView {
  timezone: string;
  revision: number;
  navigate: (page: OperationsPage) => void;
  openTarget: OpenTarget;
}

export const DenyOperations = createContext<() => void>(() => undefined);

type ReadResult<T> = { path: OperationsPath; revision: number; data?: T; error?: OperationsError };

export function useOperationsRead<T>(path: OperationsPath, revision: number) {
  const denied = useContext(DenyOperations);
  const [result, setResult] = useState<ReadResult<T>>();
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    async function read() {
      try {
        const response = await operationsGet(path, signal);
        const data = await response.json() as T;
        if (!signal.aborted) setResult({ path, data, revision });
      } catch (reason) {
        if (signal.aborted) return;
        const error = reason instanceof OperationsError ? reason : new OperationsError(0);
        if (error.status === 403) denied();
        setResult({ path, error, revision });
      }
    }
    void read();
    return () => controller.abort();
  }, [path, revision, denied]);
  // 改变筛选或对象时，渲染这一帧也不能沿用上一个对象的结果。
  return result?.path === path ? result : { path, revision };
}

export function ReadState({ error }: { error?: OperationsError }) {
  if (!error) return <p role="status">正在读取…</p>;
  return <p role="alert" className="ops-warning">{error.status === 0
    ? "维护服务已断开，无法确认最新状态。断开观察不会停止运行。" : error.message}</p>;
}

export function PartialNotice() {
  return <p className="ops-warning" role="status">记录不全，部分证据无法核对。以下仅显示可读取的记录。</p>;
}

export function stamp(value: string | null | undefined, timezone: string) {
  return value ? new Date(value).toLocaleString("zh-CN", {
    timeZone: timezone, dateStyle: "medium", timeStyle: "medium", hourCycle: "h23",
  }) : "未知";
}

export const purposes: Record<string, string> = {
  workbench: "工作台对话", assistant: "个人助理", background: "后台任务",
  followup: "主动跟进", history: "历史整理", context_compaction: "上下文压缩",
  embedding: "向量化", unassigned: "未归类",
};

export const states: Record<string, string> = {
  success: "成功", completed: "已完成", running: "执行中", waiting: "等待中", active: "尚未结束",
  waiting_approval: "等待审批", waiting_delegation: "等待子任务", waiting_recovery: "等待恢复",
  committing: "正在提交", failed: "失败", cancelling: "正在取消", cancelled: "已取消",
  interrupted: "已中断", abandoned: "已放弃", incomplete: "证据不完整", unknown: "状态未知",
};

export function timeRange(from: string, to: string, timezone: string) {
  if (from && to && from > to) throw new Error("开始日期不能晚于结束日期。");
  const params = new URLSearchParams();
  if (from) params.set("start", dateTimeToRfc3339(from, "00:00", timezone));
  // 结束日按个人时区的次日零点排除，跨夏令时也不固定加 24 小时。
  if (to) params.set("end", dateTimeToRfc3339(addDaysToDateInput(to, 1), "00:00", timezone));
  return params;
}

export function usePagedQuery(defaults: URLSearchParams) {
  const [filters, setFilters] = useState(defaults);
  const [cursors, setCursors] = useState<string[]>([]);
  const [invalid, setInvalid] = useState("");
  const query = new URLSearchParams(filters);
  if (cursors.length) query.set("cursor", cursors[cursors.length - 1]);
  function apply(next: URLSearchParams) {
    setInvalid("");
    setCursors([]);
    setFilters(next);
  }
  function submit(form: HTMLFormElement, timezone: string) {
    const fields = new FormData(form);
    try {
      const next = timeRange(String(fields.get("from")), String(fields.get("to")), timezone);
      for (const [key, value] of fields) {
        if (key !== "from" && key !== "to" && String(value).trim()) next.set(key, String(value).trim());
      }
      if (next.has("run_id") && next.has("root_run_id")) {
        setInvalid("根运行 ID 和单运行 ID 只能选填一种。");
        return;
      }
      apply(next);
    } catch (reason) {
      setInvalid(reason instanceof Error ? reason.message : "日期范围无效");
    }
  }
  return { filters, query, apply, submit, invalid, cursors, setCursors };
}

type PagedQuery = ReturnType<typeof usePagedQuery>;

export function Pager({ page, next }: { page: PagedQuery; next: string | null }) {
  const { cursors, setCursors } = page;
  if (!cursors.length && !next) return null;
  return <nav className="ops-actions" aria-label="分页">
    <button type="button" disabled={!cursors.length} onClick={() => setCursors(cursors.slice(0, -1))}>上一页</button>
    <span>第 {cursors.length + 1} 页</span>
    <button type="button" disabled={!next} onClick={() => next && setCursors([...cursors, next])}>下一页</button>
  </nav>;
}

export function CommonFilters({ from, to, filters }: { from: string; to: string; filters: URLSearchParams }) {
  return <>
    <label>开始日期<input type="date" name="from" defaultValue={from} /></label>
    <label>结束日期（含）<input type="date" name="to" defaultValue={to} /></label>
    <label>用途<select name="purpose" defaultValue={filters.get("purpose") || ""}>
      <option value="">全部用途</option>
      {Object.entries(purposes).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
    </select></label>
    <label>模型<input name="model" defaultValue={filters.get("model") || ""} /></label>
  </>;
}
