import { useContext, useLayoutEffect, useRef, useState } from "react";
import { desktopLocal, saveDesktopFile } from "./desktop/transport";
import { operationsGet, OperationsError, type RunDetail, type RunsPage } from "./operationsApi";
import { CommonFilters, DenyOperations, Pager, PartialNotice, ReadState, purposes, stamp, states,
  useOperationsRead, usePagedQuery, type OperationsView } from "./OperationsShared";
import { Attempts } from "./OperationsUsage";
import { addDaysToDateInput, dateTimeInputValue } from "./reminderTime";

const steps: Record<string, string> = {
  run: "整体运行", llm: "模型调用", tool: "工具执行", approval: "审批", delegation: "委派",
};

const evidence: Record<string, string> = {
  tool_effect_unknown: "工具效果未知，请先核对外部结果，再决定是否重试。",
  observation_changed: "读取期间运行状态发生变化，请刷新核对。",
  snapshot_unreadable: "无法读取完整运行快照。", usage_unavailable: "用量暂不可读。",
  missing_event_pair: "追踪缺少配对事件。", missing_context_version: "缺少上下文版本。",
  missing_message: "缺少消息记录。", unsupported_event: "存在无法解析的事件。",
  conflicting_reference: "事件引用冲突。", log_partial: "仅能核对部分日志。",
  log_unavailable: "日志不可用。", log_warning: "关联日志有警告。", log_error: "关联日志有错误。",
};

// 只接受安全摘要的固定字段。遇到错误页或意外附加的原始数据就拒绝整份响应，
// 不在客户端删改字段再序列化，否则看到和下载的字节将不同。
const diagnosticFields = new Set([
  "format", "program", "run", "partial", "state", "reason_code", "issues", "steps", "attempts",
  "number", "kind", "duration_ms", "missing", "http_status", "input_tokens", "output_tokens", "cached_input_tokens",
]);

function DiagnosticExport({ runId, onRevoked }: { runId: string; onRevoked: () => void }) {
  const denied = useContext(DenyOperations);
  const [preview, setPreview] = useState<ArrayBuffer>();
  const [pending, setPending] = useState(false);
  const [message, setMessage] = useState("");
  const request = useRef<AbortController | null>(null);
  useLayoutEffect(() => () => request.current?.abort(), []);
  function cancel() {
    request.current?.abort();
    setPending(false);
    setPreview(undefined);
    setMessage("");
  }
  async function read() {
    const controller = new AbortController();
    request.current = controller;
    setPending(true);
    setMessage("");
    try {
      const response = await operationsGet(`/runs/${encodeURIComponent(runId)}/diagnostic`, controller.signal);
      const bytes = await response.arrayBuffer();
      if (controller.signal.aborted) return;
      if (!preview) {
        const text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
        const data = JSON.parse(text, (_key: string, value: unknown) => {
          if (value && typeof value === "object" && !Array.isArray(value)
            && Object.keys(value).some((key) => !diagnosticFields.has(key))) throw new Error("摘要包含未知字段");
          return value;
        });
        if (data?.format !== 1 || data.run !== 1) throw new Error("摘要格式无效");
        setPreview(bytes);
        return;
      }
      setPreview(undefined);
      const previous = new Uint8Array(preview);
      if (bytes.byteLength !== previous.length || new Uint8Array(bytes).some((value, i) => value !== previous[i])) {
        setMessage("诊断内容已变化，请重新预览后再保存。");
        return;
      }
      const filename = "dotclaw-diagnostic.json";
      if (desktopLocal()) {
        await saveDesktopFile(filename, new Uint8Array(bytes));
        return;
      }
      const url = URL.createObjectURL(new Blob([bytes], { type: "application/json" }));
      try {
        const link = document.createElement("a");
        link.href = url;
        link.download = filename;
        link.click();
      } finally {
        URL.revokeObjectURL(url);
      }
    } catch (reason) {
      if (controller.signal.aborted) return;
      setPreview(undefined);
      if (reason instanceof OperationsError && reason.status === 403) denied();
      else if (reason instanceof OperationsError && reason.status === 404) onRevoked();
      else setMessage("诊断摘要未能读取或保存，请重新预览。");
    } finally {
      if (!controller.signal.aborted) setPending(false);
    }
  }

  return <section className="ops-section" aria-label="安全诊断摘要">
    <h2>安全诊断摘要</h2>
    <p className="ops-note">仅含包内编号、状态、耗时、错误码和用量等固定字段。保存时重新核对内容，仅下载到本机。</p>
    {preview && <pre aria-label="诊断预览">{new TextDecoder().decode(preview)}</pre>}
    {message && <p role="alert" className="ops-warning">{message}</p>}
    <div className="ops-actions">
      <button type="button" className="primary-button" disabled={pending} onClick={() => void read()}>
        {pending ? "正在核对…" : preview ? "保存到本机" : "预览诊断摘要"}
      </button>
      {(preview || pending) && <button type="button" onClick={cancel}>取消预览</button>}
    </div>
  </section>;
}

function RunDiagnosis({ runId, view, select }: {
  runId: string; view: OperationsView; select: (id?: string) => void;
}) {
  const [revoked, setRevoked] = useState(false);
  return <>
    <button className="ops-back" type="button" onClick={() => select()}>← 返回运行列表</button>
    {revoked ? <ReadState error={new OperationsError(404)} />
      : <RunObservation runId={runId} view={view} select={select} onRevoked={() => setRevoked(true)} />}
  </>;
}

function RunObservation({ runId, view, select, onRevoked }: {
  runId: string; view: OperationsView; select: (id: string) => void; onRevoked: () => void;
}) {
  const { data: run, error } = useOperationsRead<RunDetail>(`/runs/${encodeURIComponent(runId)}`, view.revision);
  if (!run) return <ReadState error={error} />;
  const last = run.steps.filter((step) => step.kind !== "run" && step.state === "completed").at(-1);
  const failed = run.steps.filter((step) => step.kind !== "run" && step.state === "failed").at(-1);
  const issues = new Set([...run.issues, ...(run.log_evidence || [])]);
  if (run.reason_code === "tool_outcome_uncertain") issues.add("tool_effect_unknown");
  return <>
    <section className="ops-section">
      <h2>运行诊断 · {run.committing ? "正在提交" : states[run.state] || run.state}</h2>
      <p>{purposes[run.purpose] || run.purpose} · {run.run_id}</p>
      <p className="ops-note">开始 {stamp(run.started_at, view.timezone)}{!run.committing && run.ended_at && ` · 结束 ${stamp(run.ended_at, view.timezone)}`}</p>
      {run.partial && <PartialNotice />}
      {run.reason_code && <p className="ops-warning">运行错误码 {run.reason_code}</p>}
      {[...issues].map((code) =>
        <p key={code} className={code === "tool_effect_unknown" ? "ops-warning" : "ops-note"}>{evidence[code] || code}</p>)}
      <div className="ops-actions">
        {run.target && <button type="button" onClick={() => view.openTarget(run.target!)}>返回原处理入口</button>}
        <button type="button" onClick={() => view.navigate({ kind: "usage", runId })}>查看本次用量</button>
        {run.root_run_id && <button type="button" onClick={() => view.navigate({ kind: "usage", rootRunId: run.root_run_id! })}>查看根运行用量</button>}
      </div>
    </section>
    <section className="ops-section">
      <h2>执行步骤</h2>
      {last && <p>最后成功步骤 · {last.sequence} {steps[last.kind] || last.kind}</p>}
      {failed && <p className="ops-warning">失败位置 · {failed.sequence} {steps[failed.kind] || failed.kind}</p>}
      {!run.steps.length && <p>暂无可核对的步骤证据。</p>}
      <ol className="ops-rows">{run.steps.map((step) => <li className="ops-row" key={step.sequence}>
        <strong>{step.sequence} · {steps[step.kind] || step.kind}</strong>
        <span>{states[step.state] || step.state}{step.reason_code && ` · ${step.reason_code}`}</span>
        <span className="ops-note">{step.evidence && <>{step.evidence === "trace" ? "追踪记录" : step.evidence} · </>}
          {step.duration_ms == null ? "耗时未知" : `${step.duration_ms} 毫秒`}</span>
      </li>)}</ol>
      {run.related_runs.length > 0 && <div className="ops-actions">
        关联运行 {run.related_runs.map((id) => <button type="button" key={id} onClick={() => select(id)}>{id}</button>)}
      </div>}
    </section>
    {run.legacy.length > 0 && <section className="ops-section">
      <h2>历史报告值</h2>
      <p className="ops-warning">旧事件中的零值不能确认为真实零。历史报告值不计入尝试数、覆盖率或费用。</p>
      {run.legacy.map((row) => <p key={row.sequence}>事件 {row.sequence} · {stamp(row.occurred_at, view.timezone)} · 输入 {row.input_tokens ?? "未知"} · 输出 {row.output_tokens ?? "未知"}</p>)}
    </section>}
    {run.attempts.length > 0 && <section className="ops-section"><h2>实际尝试</h2>
      <Attempts attempts={run.attempts} view={view} />
    </section>}
    <DiagnosticExport runId={runId} onRevoked={onRevoked} />
  </>;
}

function RunList({ view, page, select }: {
  view: OperationsView; page: ReturnType<typeof usePagedQuery>; select: (id: string) => void;
}) {
  const { data, error } = useOperationsRead<RunsPage>(`/runs?${page.query}`, view.revision);
  const { filters } = page;
  const date = (key: string) => dateTimeInputValue(filters.get(key)!, view.timezone).date;
  return <section className="ops-section">
    <h2>运行列表</h2>
    <form className="ops-filters" key={String(filters)} onSubmit={(event) => {
      event.preventDefault(); page.submit(event.currentTarget, view.timezone);
    }}>
      <CommonFilters filters={filters} from={filters.has("start") ? date("start") : ""}
        to={filters.has("end") ? addDaysToDateInput(date("end"), -1) : ""} />
      <label>错误码<input name="error_code" defaultValue={filters.get("error_code") || ""} /></label>
      <div className="ops-actions">
        <button className="primary-button" type="submit">查询运行</button>
        <button type="reset" onClick={() => page.apply(new URLSearchParams())}>清空</button>
      </div>
    </form>
    {page.invalid && <p role="alert" className="ops-warning">{page.invalid}</p>}
    {!data ? <ReadState error={error} /> : <>
      {data.partial && <PartialNotice />}
      {!data.items.length && !data.partial && <p>没有符合条件的运行。</p>}
      <div className="ops-rows">{data.items.map((item) =>
        <button type="button" key={item.run_id} className="ops-row" onClick={() => select(item.run_id)}>
          <div><strong>{purposes[item.purpose] || item.purpose} · {states[item.state] || item.state}</strong>
            <p className="ops-note">{item.run_id}</p></div>
          <span>{item.partial && "记录不全 "}{item.reason_code}</span>
          <span>{stamp(item.started_at, view.timezone)} ›</span>
        </button>)}</div>
      <Pager page={page} next={data.next_cursor} />
    </>}
  </section>;
}

export function OperationsRuns({ view, initialRun }: { view: OperationsView; initialRun?: string }) {
  const [runId, setRunId] = useState(initialRun);
  const page = usePagedQuery(new URLSearchParams());
  return runId ? <RunDiagnosis key={runId} runId={runId} view={view} select={setRunId} />
    : <RunList view={view} page={page} select={setRunId} />;
}
