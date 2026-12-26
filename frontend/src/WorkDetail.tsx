import { useCallback, useEffect, useState } from "react";
import { ArrowLeft, RefreshCw } from "lucide-react";
import { desktopConnected } from "./desktop/transport";
import { ApiError, changeWork, getAwarenessEvent, getAwarenessReport, getBackgroundJob, getWorkDetail, listTaskAttentions, listWorkHistory } from "./api";
import { EventText } from "./FollowupEvidence";
import { useWorkPages } from "./useBackgroundTasks";
import type { GroupKind, WorkAttention, WorkFilter, WorkGroup, WorkKind, WorkReceipt, WorkRefs, WorkTarget } from "./types";

const kinds: Record<WorkKind, string> = { collection: "采集", event_review: "感知判断", task_review: "事务判断", delegation: "委托执行" };
const statusLabels: Record<string, string> = {
  baselining: "建立基线", active: "进行中", blocked: "已阻塞", stopped: "已停止", archived: "已归档",
  pending: "待处理", running: "运行中", applied: "已应用", failed: "失败", stale: "已过期", interrupted: "已中断",
  queued: "排队中", preparing: "准备中", dispatched: "运行中", settled: "已结束", completed: "已完成",
  finished: "已完成", cancelled: "已取消", expired: "已过期", partial: "部分完成", needs_attention: "需要关注",
  superseded: "已取代", baseline: "基线记录", claimed: "已领取", accepted: "已受理",
  covered: "已覆盖", unavailable: "暂时无法核实", unresolved: "尚有未决判断或冲突",
  new: "新事实", same: "相同事实", older: "较早事实", conflict: "存在冲突", correction: "更正", update: "新进展",
  scheduled: "定时采集", resync: "重新同步", retry: "重试", manual: "手动触发",
  contact: "已联系", wait: "继续等待",
};
export const workStatus = (value: string) => statusLabels[value] || value;
export const workTime = (value: string) => value
  ? new Date(value).toLocaleString("zh-CN", { dateStyle: "medium", timeStyle: "short" }) : "暂无记录";

type OpenWork = (target: WorkTarget) => void;
type Navigation = {
  onWork: OpenWork; onSelect: (job: string, execution: string | null) => void; onOpenTask: (id: string) => void;
};
const labels = { stop: "停止采集", close: "停止关注", retry: "重试" };

function WorkActions({ resource, id, title, version, actions, onChanged, onWork }: {
  resource: "attentions" | "sources" | "checks"; id: string; title: string; version: number;
  actions: string[]; onChanged: () => void; onWork: OpenWork;
}) {
  const [confirm, setConfirm] = useState<keyof typeof labels | null>(null);
  const [request, setRequest] = useState<{ action: keyof typeof labels; requestId: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [receipt, setReceipt] = useState<WorkReceipt | null>(null);
  async function submit(action: keyof typeof labels, requestId: string = crypto.randomUUID()) {
    setBusy(true); setError(""); setConfirm(null);
    try {
      const result = await changeWork(resource, id, action, version, requestId);
      setReceipt(result); setRequest(null); onChanged();
    } catch (reason) {
      const rejected = reason instanceof ApiError && reason.status >= 400 && reason.status < 500;
      setRequest(rejected ? null : { action, requestId });
      setError(reason instanceof Error ? reason.message : "操作结果未确认");
    } finally { setBusy(false); }
  }
  if (receipt) return <p role="status">请求已受理 · {workStatus(receipt.status)} · 涉及 {receipt.affected_ids.length} 项
    {receipt.new_check_id && <button type="button" onClick={() => onWork({ kind: "check", id: receipt.new_check_id! })}>查看新判断</button>}
  </p>;
  if (!actions.length) return null;
  return <div className="work-actions">
    {error && <p role="alert">{error}{!request && <button type="button" onClick={onChanged}>刷新最新状态</button>}</p>}
    {request ? <button type="button" disabled={busy} onClick={() => void submit(request.action, request.requestId)}>按原请求重试</button>
      : confirm ? <div className="work-confirm">
        <p>确认{labels[confirm]}「{title}」？</p>
        <p>{confirm === "stop" ? "此来源将不再读取新内容。已有证据、其他来源和关注会保留。" :
          "仅结束这项等待，取消它的复查和约定汇报。其他关注、事务进度和普通提醒不受影响。"}</p>
        <button type="button" onClick={() => setConfirm(null)}>取消</button>
        <button type="button" onClick={() => void submit(confirm)}>确认{labels[confirm]}</button>
      </div> : (Object.keys(labels) as Array<keyof typeof labels>).filter((action) => actions.includes(action)).map((action) =>
        <button type="button" key={action} disabled={busy} onClick={() => action === "retry" ? void submit(action) : setConfirm(action)}>
          {action === "retry" ? resource === "sources" ? "重试采集" : "重试判断" : labels[action]}
        </button>)}
  </div>;
}

function AttentionInfo({ item, onWork, onChanged }: { item: WorkAttention; onWork: OpenWork; onChanged: () => void }) {
  return <>
    <p className="work-muted">{item.kind === "task_progress" ? "事务进度" : "独立等待"} · {workStatus(item.status)}</p>
    {item.progress_summary && <p>{item.progress_summary}</p>}
    {item.waiting_for && <p>等待对象 · {item.waiting_for}</p>}
    {item.expected_result && <p>预期结果 · {item.expected_result}</p>}
    {item.expected_at && <p>预计时间 · {workTime(item.expected_at)}</p>}
    {item.end_condition && <p>结束条件 · {item.end_condition}</p>}
    {item.next_check_at && <p>下次复查 · {workTime(item.next_check_at)}</p>}
    {item.report_at && <p>约定汇报 · {workTime(item.report_at)}</p>}
    {item.latest_basis && <button type="button" onClick={() => onWork({ kind: "event", id: item.latest_basis! })}>查看最新依据</button>}
    {item.kind === "watch" && <WorkActions key={item.version} resource="attentions" id={item.id} title={item.title}
      version={item.version} actions={item.actions} onChanged={onChanged} onWork={onWork} />}
  </>;
}

export function TaskAttentions({ taskId, onWork }: { taskId: string; onWork: OpenWork }) {
  const [open, setOpen] = useState(false);
  const read = useCallback((cursor: string | undefined, signal: AbortSignal) => listTaskAttentions(taskId, cursor, signal), [taskId]);
  const page = useWorkPages(read, open);
  return <details className="task-attentions" onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary>关联关注</summary>
    {open && <>
      {page.error && <p role="alert">{page.error}<button type="button" onClick={() => void page.refresh()}>重新读取</button></p>}
      {page.pending && <p role="status">正在读取关注…</p>}
      {!page.error && !page.pending && !page.items.length && <p>暂无关联关注</p>}
      {page.items.map((item) => <section key={item.id}>
        <strong>{item.title}</strong>
        <AttentionInfo item={item} onWork={onWork} onChanged={() => void page.refresh()} />
        <button type="button" onClick={() => onWork({ kind: "attention", id: item.id })}>查看关注历史</button>
      </section>)}
      {page.next && <button type="button" disabled={!!page.pending} onClick={() => void page.loadMore()}>加载更多关注</button>}
    </>}
  </details>;
}

export function WorkReferences({ refs, onWork, onOpenTask, onSelect, current }: Navigation & { refs: WorkRefs; current?: WorkTarget }) {
  return <div className="work-refs">
    {refs.unlinked && <span className="work-muted">无关联</span>}
    {refs.task_ids.map((id, i) => <button type="button" title={id} key={id} onClick={() => onOpenTask(id)}>关联事务 {i + 1}</button>)}
    {refs.source_ids.filter((id) => current?.kind !== "source" || id !== current.id).map((id, i) =>
      <button type="button" title={id} key={`s:${id}`} onClick={() => onWork({ kind: "source", id })}>来源 {i + 1}</button>)}
    {refs.attention_ids.filter((id) => current?.kind !== "attention" || id !== current.id).map((id, i) =>
      <button type="button" title={id} key={`a:${id}`} onClick={() => onWork({ kind: "attention", id })}>关注 {i + 1}</button>)}
    {refs.links.map((link, i) => <div key={i} className="work-link">
      <span>{link.scope === "job" ? "整项委托" : "仅本轮"}</span>
      {link.check_id && <button type="button" onClick={() => onWork({ kind: "check", id: link.check_id! })}>关联判断</button>}
      {link.attention_id && <button type="button" onClick={() => onWork({ kind: "attention", id: link.attention_id! })}>关联关注</button>}
      {current?.kind !== "job" && <button type="button" onClick={() => onSelect(link.job_id, link.execution_id)}>查看委托</button>}
    </div>)}
  </div>;
}

function WorkHistory({ kind, id, filter, ...nav }: Navigation & { kind: GroupKind; id: string; filter: WorkFilter }) {
  const read = useCallback((cursor: string | undefined, signal: AbortSignal) =>
    listWorkHistory(kind, id, { ...filter, status: undefined }, cursor, signal), [kind, id, filter]);
  const page = useWorkPages(read);
  return <section className="work-history">
    <div className="work-row"><h2>{kind === "job" ? "执行与归属" : "工作历史"}</h2>
      <button type="button" disabled={!!page.pending} onClick={() => void page.refresh()}>刷新历史</button></div>
    {page.pending && <p role="status">正在读取历史…</p>}
    {page.error && <p role="alert">{page.error}</p>}
    {!page.pending && !page.error && !page.items.length && <p>暂无符合条件的历史记录。</p>}
    {page.items.map((row) => <article key={`${row.kind}:${row.id}`}>
      <div className="work-row"><strong>{kinds[row.kind]} · {workStatus(row.status)}</strong><time dateTime={row.at}>{workTime(row.at)}</time></div>
      {row.summary && <p>{row.summary}</p>}
      {row.error_code && <p className="work-warning">{row.error_code}</p>}
      {row.run_id && <p className="work-muted">运行 <code>{row.run_id}</code></p>}
      <div className="work-refs">
        {row.kind === "delegation" ? row.job_id && row.execution_id &&
          <button type="button" onClick={() => nav.onSelect(row.job_id!, row.execution_id)}>查看本轮执行</button>
          : <button type="button" onClick={() => nav.onWork({ kind: row.kind === "collection" ? "collection" : "check", id: row.id })}>查看{kinds[row.kind]}</button>}
        {row.notification_id && row.kind !== "delegation" && <button type="button" onClick={() => nav.onWork({ kind: "report", id: String(row.notification_id) })}>查看汇报</button>}
      </div>
      <WorkReferences refs={row} current={{ kind, id }} {...nav} />
    </article>)}
    {page.next && <button type="button" disabled={!!page.pending} onClick={() => void page.loadMore()}>加载更早记录</button>}
  </section>;
}

async function loadDetail(target: WorkTarget, signal: AbortSignal) {
  const { id, kind } = target;
  switch (kind) {
    case "source": return { kind, value: await getWorkDetail("sources", id, signal) } as const;
    case "attention": return { kind, value: await getWorkDetail("attentions", id, signal) } as const;
    case "check": return { kind, value: await getWorkDetail("checks", id, signal) } as const;
    case "collection": return { kind, value: await getWorkDetail("collections", id, signal) } as const;
    case "event": return { kind, value: await getAwarenessEvent(id, signal) } as const;
    case "report": return { kind, value: await getAwarenessReport(Number(id), signal) } as const;
    case "job": return { kind, value: await getBackgroundJob(id, signal) } as const;
  }
}

const titles = { source: "来源采集", attention: "持续关注", check: "判断详情", collection: "采集详情",
  event: "事件依据", report: "主动消息", job: "后台委托" };

export function WorkDetail({ target, group, filter, backLabel, onBack, onOpenNavigation, onFilter, ...nav }: Navigation & {
  backLabel?: string;
  target: WorkTarget; group?: WorkGroup; filter: WorkFilter; onBack: () => void; onOpenNavigation: () => void; onFilter: (filter: WorkFilter, label: string) => void;
}) {
  const [data, setData] = useState<Awaited<ReturnType<typeof loadDetail>> | null>(null);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  const refresh = () => setRevision((n) => n + 1);
  const { kind, id } = target;
  useEffect(() => {
    const controller = new AbortController();
    setError("");
    void loadDetail({ kind, id }, controller.signal).then((detail) => {
      if (controller.signal.aborted) return;
      const actualId = detail.kind === "job" ? detail.value.job.id
        : detail.kind === "report" ? String(detail.value.notification_id) : detail.value.id;
      if (id !== actualId) throw new Error("读取的记录与当前工作不一致，请重新打开。");
      setData(detail);
    }).catch((reason) => {
      if (controller.signal.aborted) return;
      setData(null);
      setError(reason instanceof Error ? reason.message : "读取详情失败");
    });
    return () => controller.abort();
  }, [kind, id, revision]);
  const info = data?.kind === "attention" || data?.kind === "source" ? data.value : null;
  const job = data?.kind === "job" ? data.value.job : null;
  const status = info?.status ?? job?.lifecycle;
  return <section className="background-detail">
    <header className="background-detail__header">
      <button className="menu-button" type="button" onClick={onOpenNavigation}>☰</button>
      <button type="button" onClick={onBack}>{desktopConnected() && <ArrowLeft size={16} aria-hidden />}{backLabel || "返回"}</button>
      <div><h1>{info?.title || job?.title || titles[kind]}</h1>
        {status && <p>{titles[kind]} · {workStatus(status)}</p>}
      </div>
      <button type="button" onClick={refresh} aria-label="刷新" title="刷新">{desktopConnected() ? <RefreshCw size={16} aria-hidden /> : "刷新"}</button>
    </header>
    {error && <p className="background-detail__error" role="alert">{error}<button type="button" onClick={refresh}>重新读取</button></p>}
    {!data && !error && <p role="status">正在读取详情…</p>}
    {info && <section>
      <div className="work-counts">
        <span>采集 <strong>{info.collection_count}</strong></span><span>判断 <strong>{info.review_count}</strong></span>
        <span>运行 <strong>{info.run_count}</strong></span>
      </div>
      {info.unchanged_count > 0 && <p className="work-muted">{info.unchanged_count} 次没有变化
        {info.last_unchanged_at && ` · 最近一次 ${workTime(info.last_unchanged_at)}`}</p>}
      {info.error_code && <p className="work-warning">{info.error_code}</p>}
      {data?.kind === "source" && <>
        <p>每 {data.value.interval} 秒读取一次{data.value.next_at && ` · 下次 ${workTime(data.value.next_at)}`}</p>
        <p>最近成功 · {data.value.last_success ? workTime(data.value.last_success) : "尚未成功读取"}</p>
        {data.value.coverage_from && <p>覆盖起点 · {workTime(data.value.coverage_from)}</p>}
        {data.value.gap && <p className="work-warning">采集存在缺口，尚不能确认这段时间的变化。</p>}
        <WorkActions resource="sources" key={data.value.version} id={id} title={info.title} version={data.value.version}
          actions={data.value.actions} onChanged={refresh} onWork={nav.onWork} />
      </>}
      {data?.kind === "attention" && <AttentionInfo item={data.value} onWork={nav.onWork} onChanged={refresh} />}
      <div className="work-refs">
        <button type="button" onClick={() => onFilter(kind === "source" ? { source_id: id } : { attention_id: id }, info.title)}>筛选相关工作</button>
        {info.task_ids.map((task, index) => <button type="button" key={task} onClick={() => onFilter({ task_id: task }, `${info.title} · ${index + 1}`)}>按关联事务 {index + 1} 筛选</button>)}
      </div>
      <WorkReferences refs={info} current={target} {...nav} />
    </section>}
    {job && <section>
      <h2>委托内容</h2><p>{job.objective}</p>
      {group && <WorkReferences refs={group} current={target} {...nav} />}
      <button type="button" onClick={() => nav.onSelect(job.id, null)}>管理整项委托</button>
    </section>}
    {data && (kind === "source" || kind === "attention" || kind === "job") &&
      <WorkHistory key={revision} kind={kind} id={id} filter={filter} {...nav} />}
    {data?.kind === "collection" && <section>
      <h2>{workStatus(data.value.status)} · {workTime(data.value.started)}</h2>
      <p>{workStatus(data.value.trigger)} · 计划于 {workTime(data.value.due)}</p>
      <p>读取 {data.value.page_count} 页 · {data.value.item_count} 条 · 新增 {data.value.new_count} 条</p>
      <p>来源版本 {data.value.source_version} · {data.value.finished ? `结束于 ${workTime(data.value.finished)}` : "尚未结束"}</p>
      <p>来源当前状态 · {workStatus(data.value.current_coverage.status)}
        {data.value.current_coverage.gap ? " · 存在覆盖缺口" : ""}</p>
      {data.value.current_coverage.coverage_from && <p>当前覆盖起点 · {workTime(data.value.current_coverage.coverage_from)}</p>}
      {data.value.current_coverage.last_success && <p>最近成功读取 · {workTime(data.value.current_coverage.last_success)}</p>}
      {data.value.error_code && <p className="work-warning">{data.value.error_code}</p>}
      <WorkReferences refs={data.value} {...nav} />
      {data.value.events.map((event) => <button type="button" key={event.id} onClick={() => nav.onWork({ kind: "event", id: event.id })}>
        {event.fields.title || event.fields.text || "查看事件"} · {workStatus(event.status)}</button>)}
    </section>}
    {data?.kind === "check" && <section>
      <h2>{kinds[data.value.kind]} · {workStatus(data.value.status)}</h2>
      <p>{workTime(data.value.at)} · 第 {data.value.attempt} 次尝试</p>
      <p className="work-muted">判断 <code>{data.value.id}</code></p>
      {data.value.relation_kind && <p>事实关系 · {workStatus(data.value.relation_kind)}</p>}
      {data.value.trigger_kind === "watch_due" && data.value.coverage && <p>来源覆盖 · {workStatus(data.value.coverage)}</p>}
      {data.value.summary && <p>{data.value.kind === "task_review" ? workStatus(data.value.summary) : data.value.summary}</p>}
      {data.value.error_code && <p className="work-warning">{data.value.error_code}</p>}
      {data.value.retry_at && <p>计划重试 · {workTime(data.value.retry_at)}</p>}
      {data.value.run_id && !data.value.attempts.some((attempt) => attempt.run_id === data.value.run_id) && <p>运行 <code>{data.value.run_id}</code></p>}
      {data.value.attempts.map((attempt) => <p key={attempt.attempt}>
        尝试 {attempt.attempt} · {attempt.outcome && workStatus(attempt.outcome)} · 运行 <code>{attempt.run_id}</code></p>)}
      <div className="work-refs">
        {data.value.event_id && <button type="button" onClick={() => nav.onWork({ kind: "event", id: data.value.event_id! })}>查看事件依据</button>}
        {data.value.prior_check_id && <button type="button" onClick={() => nav.onWork({ kind: "check", id: data.value.prior_check_id! })}>查看前次判断</button>}
        {data.value.notification_id && <button type="button" onClick={() => nav.onWork({ kind: "report", id: String(data.value.notification_id) })}>查看汇报原文</button>}
      </div>
      <WorkReferences refs={data.value} {...nav} />
      {data.value.kind === "event_review" && <WorkActions resource="checks" id={id} title={titles.check} version={data.value.attempt}
        actions={data.value.actions} onChanged={refresh} onWork={nav.onWork} />}
    </section>}
    {data?.kind === "event" && <section>
      <h2>{workStatus(data.value.status)} · 版本 {data.value.revision}</h2>
      <EventText event={data.value} />
      <div className="work-refs">
        <button type="button" onClick={() => nav.onWork({ kind: "source", id: data.value.source_id })}>查看来源</button>
        {data.value.check_id && <button type="button" onClick={() => nav.onWork({ kind: "check", id: data.value.check_id! })}>查看当时判断</button>}
        {data.value.current && data.value.current.check_id !== data.value.check_id &&
          <button type="button" onClick={() => nav.onWork({ kind: "check", id: data.value.current!.check_id })}>查看最新判断</button>}
        {data.value.previous_event_id && <button type="button" onClick={() => nav.onWork({ kind: "event", id: data.value.previous_event_id! })}>上一版证据</button>}
      </div>
    </section>}
    {data?.kind === "report" && <section>
      <h2>{data.value.title}</h2><time dateTime={data.value.created_at}>{workTime(data.value.created_at)}</time>
      <p className="background-detail__pre-wrap">{data.value.body}</p>
      {data.value.basis_status === "unavailable" && <p>原始依据不可用。</p>}
      {data.value.superseded_at && <p>这条消息已被取代。</p>}
      {data.value.current?.summary && <p>最新进展 · {data.value.current.summary}</p>}
      <div className="work-refs">
        {data.value.check_id && <button type="button" onClick={() => nav.onWork({ kind: "check", id: data.value.check_id! })}>查看当时判断</button>}
        {data.value.superseded_by_id && <button type="button" onClick={() => nav.onWork({ kind: "report", id: String(data.value.superseded_by_id) })}>查看替代消息</button>}
      </div>
    </section>}
  </section>;
}
