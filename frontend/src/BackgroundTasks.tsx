import { useEffect, useRef, useState } from "react";
import { ArrowLeft, Database, Eye, ListChecks, RefreshCw, RotateCcw, Workflow } from "lucide-react";
import { desktopConnected } from "./desktop/transport";
import { getBackgroundExecution, listBackgroundJobs } from "./api";
import { BackgroundTaskDetail } from "./BackgroundTaskDetail";
import { WorkDetail, workStatus, workTime } from "./WorkDetail";
import { useBackgroundTasks } from "./useBackgroundTasks";
import type { BackgroundJobListItem, BackgroundLifecycle, GroupKind, WorkFilter, WorkKind, WorkTarget } from "./types";
import "./background-workspace.css";

const lifecycleLabels: Record<BackgroundLifecycle | "all", string> = { all: "未归档", active: "安排中", stopped: "已停止", finished: "已完成", expired: "已过期", archived: "已归档" };
const groupLabels = { source: "来源采集", attention: "持续关注", job: "后台委托" };
const groupIcons = { source: Database, attention: Eye, job: Workflow };
const tabs = { all: "全部工作", collection: "来源采集", task_review: "事务判断", event_review: "感知判断", delegation: "后台委托" };

export function BackgroundTasks({ initialType, jobId, executionId, target, backLabel, onSelect, onWork, onBack, onOpenTask, onOpenNavigation, onOpenSourceSession }: {
  initialType?: WorkKind;
  backLabel?: string;
  jobId: string | null; executionId: string | null; target: WorkTarget | null;
  onSelect: (jobId: string | null, executionId: string | null) => void; onWork: (ref: WorkTarget) => void;
  onBack: () => void; onOpenTask: (id: string) => void; onOpenNavigation: () => void; onOpenSourceSession: (id: string) => void;
}) {
  const desktop = desktopConnected();
  const listVisible = !jobId && !executionId && !target;
  const opener = useRef<HTMLButtonElement>(null);
  const [filter, setFilter] = useState<WorkFilter>(initialType ? { type: initialType } : {});
  const [ownerName, setOwnerName] = useState("");
  const page = useBackgroundTasks(listVisible, filter);
  const [lookupError, setLookupError] = useState("");
  const [lookup, setLookup] = useState(0);
  useEffect(() => {
    if (desktop && listVisible) opener.current?.focus({ preventScroll: true });
  }, [desktop, listVisible]);
  useEffect(() => {
    if (!executionId || jobId) return;
    const controller = new AbortController();
    setLookupError("");
    void getBackgroundExecution(executionId, controller.signal).then((item) => {
      if (controller.signal.aborted) return;
      if (item.id !== executionId) throw new Error("执行与当前链接不匹配");
      onSelect(item.job_id, executionId);
    }).catch((reason) => {
      if (!controller.signal.aborted) setLookupError(reason instanceof Error ? reason.message : "读取执行失败");
    });
    return () => controller.abort();
  }, [jobId, executionId, lookup]);

  const detail = jobId ? <BackgroundTaskDetail key={jobId} jobId={jobId} executionId={executionId} onBack={onBack} backLabel={backLabel}
    onSelectExecution={(id) => onSelect(jobId, id)} onOpenTask={onOpenTask} onOpenNavigation={onOpenNavigation}
    onOpenSourceSession={onOpenSourceSession} onWork={onWork} />
  : executionId ? <section className="background-detail"><header className="background-detail__header">
    <button type="button" onClick={onBack}>{desktop && <ArrowLeft size={16} aria-hidden />}{backLabel || "返回后台任务"}</button></header>
    {lookupError ? <p role="alert">{lookupError}<button type="button" onClick={() => setLookup((n) => n+1)}>重新读取</button></p>
      : <p role="status">正在定位执行…</p>}</section>
  : target ? <WorkDetail key={`${target.kind}:${target.id}`} target={target} filter={filter} backLabel={backLabel}
    group={page.items.find((item) => item.group_kind === target.kind && item.id === target.id)}
    onWork={onWork} onSelect={onSelect} onBack={onBack} onOpenTask={onOpenTask} onOpenNavigation={onOpenNavigation}
    onFilter={(value, name) => { setFilter(value); setOwnerName(name); onSelect(null, null); }} /> : null;
  if (!desktop && detail) return detail;

  const owner = filter.source_id ? "来源" : filter.attention_id ? "关注" : filter.task_id ? "事务" : "";
  const activeTab = filter.type || "all";
  const filtered = Boolean(owner || filter.status || filter.unlinked || filter.type);
  return <><section className="background-workspace" hidden={!listVisible}>
    <header className="background-workspace__header">
      <button className="menu-button" type="button" onClick={onOpenNavigation}>☰</button>
      <div><h1>后台任务</h1>{!desktop && <p>来源采集、持续关注与后台委托</p>}</div>
      <button type="button" onClick={() => void page.refresh()} disabled={!!page.pending} aria-label="刷新" title="刷新后台任务">
        {desktop ? <RefreshCw size={16} aria-hidden /> : "刷新"}
      </button>
    </header>
    <nav aria-label="工作类型">{Object.entries(tabs).map(([key, label]) => <button key={key} type="button"
      aria-pressed={activeTab === key} onClick={() => setFilter({ ...filter, type: key === "all" ? undefined : key as WorkKind,
        status: undefined, unlinked: undefined })}>{label}</button>)}</nav>
    <div className="work-filter">
      <label>状态 <select value={filter.status || ""} onChange={(event) => setFilter({ ...filter, status: event.target.value || undefined })}>
        <option value="">全部状态</option>
        {["active", "blocked", "baselining", "stopped", "finished", "expired", "archived"].map((value) =>
          <option key={value} value={value}>{workStatus(value)}</option>)}
      </select></label>
      <label><input type="checkbox" checked={!!filter.unlinked} onChange={(event) =>
        setFilter(event.target.checked ? { type: "delegation", unlinked: true } : { type: "delegation" })} /> 仅无关联委托</label>
      {owner && <button type="button" onClick={() => setFilter({ type: filter.type, status: filter.status })}>
        {owner} · {ownerName} ×
      </button>}
      {desktop && filtered && <button type="button" onClick={() => setFilter({})}><RotateCcw size={15} aria-hidden />重置筛选</button>}
    </div>
    {page.error && <p className="background-workspace__error" role="alert">{page.error}<button type="button" onClick={() => void page.refresh()}>重试</button></p>}
    {page.pending && !page.items.length && <p role="status">正在读取后台工作…</p>}
    {!page.pending && !page.items.length && !page.error && <p className="work-empty">
      {desktop && <ListChecks size={17} aria-hidden />}
      {desktop && !filtered ? "暂无后台任务" : <>没有符合条件的工作。<button type="button" onClick={() => setFilter({})}>查看全部</button></>}
    </p>}
    {(Object.keys(groupLabels) as GroupKind[]).map((kind) => {
      const rows = page.items.filter((item) => item.group_kind === kind);
      if (!rows.length) return null;
      const Icon = groupIcons[kind];
      return <section key={kind} className="work-group"><h2>{desktop && <Icon size={15} aria-hidden />}{groupLabels[kind]}</h2>
        <ul className="background-workspace__list">{rows.map((group) => <li key={group.id}>
          <button type="button" className="background-workspace__job" onClick={(event) => { opener.current = event.currentTarget; onWork({ kind: group.group_kind, id: group.id }); }}>
            <span className="background-workspace__job-heading"><strong>{group.title}</strong><span data-status={group.status}>{workStatus(group.status)}</span></span>
            <span className="work-relations">{group.unlinked ? "无关联" : [group.source_ids.length && `${group.source_ids.length} 个来源`,
                group.attention_ids.length && `${group.attention_ids.length} 项关注`, group.task_ids.length && `${group.task_ids.length} 个事务`].filter(Boolean).join(" · ")}
            </span>
            <span className="work-dates">最近 {workTime(group.last_at)}{group.next_at && ` · 下次 ${workTime(group.next_at)}`}</span>
            <span className="work-totals">采集 {group.collection_count} · 判断 {group.review_count} · 运行 {group.run_count}</span>
            {group.error_code && <span className="work-warning">异常 · {group.error_code}</span>}
          </button>
          {group.group_kind === "job" && !owner && <button className="background-workspace__task" type="button"
            onClick={(event) => { opener.current = event.currentTarget; onSelect(group.id, null); }}>管理委托</button>}
        </li>)}</ul></section>;
    })}
    {page.next && <button type="button" onClick={() => void page.loadMore()} disabled={!!page.pending}>加载更多</button>}
  </section>{detail}</>;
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
