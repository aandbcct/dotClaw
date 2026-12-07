import { useState } from "react";
import { listBackgroundJobs } from "./api";
import { BackgroundTaskDetail } from "./BackgroundTaskDetail";
import { useBackgroundTasks } from "./useBackgroundTasks";
import type { BackgroundJobListItem, BackgroundLifecycle } from "./types";
import "./background-workspace.css";

const lifecycleLabels: Record<BackgroundLifecycle | "all", string> = { all: "未归档", active: "安排中", stopped: "已停止", finished: "已完成", expired: "已过期", archived: "已归档" };
const outcomeLabels: Record<string, string> = { completed: "已完成", partial: "部分完成", failed: "失败", cancelled: "已取消", expired: "已过期", interrupted: "已中断", superseded: "已替代", needs_attention: "需要关注", queued: "排队中", preparing: "准备中", dispatched: "运行中" };

export function BackgroundTasks({ active, jobId, executionId, onSelect, onOpenTask, onOpenNavigation, onOpenSourceSession }: {
  active: boolean; jobId: string | null; executionId: string | null; onSelect: (jobId: string | null, executionId: string | null) => void; onOpenTask: (id: string) => void; onOpenNavigation: () => void; onOpenSourceSession: (id: string) => void;
}) {
  const { jobs, loading, loadingMore, error, lifecycle, setLifecycle, nextBeforeId, refresh, loadMore } = useBackgroundTasks(active && !jobId);
  if (jobId) return <BackgroundTaskDetail key={jobId} jobId={jobId} executionId={executionId} onBack={() => onSelect(null, null)} onSelectExecution={(id) => onSelect(jobId, id)} onOpenTask={onOpenTask} onOpenNavigation={onOpenNavigation} onOpenSourceSession={onOpenSourceSession} />;
  return <section className="background-workspace">
    <header className="background-workspace__header"><button className="menu-button" type="button" onClick={onOpenNavigation}>☰</button><div><h1>后台任务</h1><p>独立安排、执行记录与结果</p></div><button type="button" onClick={() => void refresh()} disabled={loading}>{loading ? "正在刷新…" : "刷新"}</button></header>
    <nav aria-label="后台任务筛选">{(Object.keys(lifecycleLabels) as Array<BackgroundLifecycle | "all">).map((value) => <button key={value} type="button" aria-pressed={lifecycle === value} onClick={() => setLifecycle(value)}>{lifecycleLabels[value]}</button>)}</nav>
    {error && <p className="background-workspace__error" role="alert">{error}<button type="button" onClick={() => void refresh()}>重试</button></p>}
    {loading && !jobs.length && <p role="status">正在读取后台任务…</p>}
    {!loading && !jobs.length && !error && <p>没有符合条件的后台任务。可在工作台或个人助理中交代新工作。</p>}
    <ul className="background-workspace__list">{jobs.map((job) => <li key={job.id}><button type="button" className="background-workspace__job" onClick={() => onSelect(job.id, job.latest_execution?.id || null)}><span className="background-workspace__job-heading"><strong>{job.title}</strong><span>{lifecycleLabels[job.lifecycle]}</span></span><span>{job.next_fire_at ? `下次执行：${new Date(job.next_fire_at).toLocaleString("zh-CN")}` : "暂无后续安排"}</span><span>{job.latest_execution ? `最近执行：${outcomeLabels[job.latest_execution.outcome || job.latest_execution.state]} · ${new Date(job.latest_execution.created_at).toLocaleString("zh-CN")}` : "尚无执行记录"}</span></button>{job.task_id && <button type="button" className="background-workspace__task" onClick={() => onOpenTask(job.task_id!)}>打开关联事务</button>}</li>)}</ul>
    {nextBeforeId && <button type="button" onClick={() => void loadMore()} disabled={loadingMore}>{loadingMore ? "正在加载…" : "加载更多"}</button>}
  </section>;
}

export function BackgroundTaskLinks({ taskId, onOpen }: { taskId: string; onOpen: (jobId: string) => void }) {
  const [expanded, setExpanded] = useState(false);
  const [jobs, setJobs] = useState<BackgroundJobListItem[] | null>(null);
  const [error, setError] = useState("");
  const [nextBeforeId, setNextBeforeId] = useState<string | null>(null);
  async function load(beforeId?: string) {
    try {
      const page = await listBackgroundJobs({ task_id: taskId, before_id: beforeId, limit: 100 });
      setJobs((current) => beforeId && current ? [...current, ...page.items.filter((item) => !current.some((entry) => entry.id === item.id))] : page.items);
      setNextBeforeId(page.next_before_id);
      setError("");
    } catch (reason) { setError(reason instanceof Error ? reason.message : "读取关联后台任务失败"); }
  }
  return <details onToggle={(event) => { const open = event.currentTarget.open; setExpanded(open); if (open && jobs === null) void load(); }}><summary>相关后台任务{jobs?.length ? `（${jobs.length}）` : ""}</summary>{expanded && error && <p role="alert">{error}<button type="button" onClick={() => void load()}>重试</button></p>}{expanded && jobs === null && !error && <p role="status">正在读取关联后台任务…</p>}{jobs && !jobs.length && <p>没有关联后台任务</p>}{jobs && jobs.length > 0 && <ul>{jobs.map((job) => <li key={job.id}><button type="button" onClick={() => onOpen(job.id)}>{job.title}</button><span>{lifecycleLabels[job.lifecycle]}</span></li>)}</ul>}{nextBeforeId && <button type="button" onClick={() => void load(nextBeforeId)}>加载更多关联任务</button>}</details>;
}
