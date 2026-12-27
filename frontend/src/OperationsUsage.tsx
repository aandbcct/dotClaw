import { useLayoutEffect, useState } from "react";
import type { Attempt, OperationsError, UsagePage, UsageTotals } from "./operationsApi";
import { CommonFilters, Pager, PartialNotice, ReadState, purposes, stamp, states,
  timeRange, useOperationsRead, usePagedQuery, type OperationsView } from "./OperationsShared";
import { addDaysToDateInput, dateTimeInputValue } from "./reminderTime";

const groups = {
  purpose: "用途", provider: "供应商", model: "实际模型", date: "日期", run_id: "运行",
};
type Dimension = keyof typeof groups;

const reasons: Record<string, string> = {
  prices_not_configured: "未配置价格表", invalid_prices: "价格配置无效", unsupported_prices: "计价方式不支持",
  prices_unreadable: "无法读取价格表", price_conflict: "多条价格冲突", price_missing: "无匹配价格",
  output_price_missing: "缺输出单价", usage_missing: "缺少用量", cache_usage_missing: "缓存量无法核对",
  invalid_response_model: "响应模型无法确认", pending: "等待结算", no_usage: "未提供用量",
  incomplete_usage: "用量字段不全", interrupted: "调用中断", unclean_shutdown: "上次关闭时覆盖未确认",
  storage_unavailable: "存储不可用", unknown: "未知", provider: "供应商报告", response: "响应", stream: "最终流式用量",
  storage_write_failed: "计量写入失败", coverage_unknown: "覆盖起点无法核实，按启用时间标记",
  history_search: "历史检索", knowledge_index: "知识索引", knowledge_search: "知识检索",
};

function label(value: string) { return reasons[value] ?? value; }

function amounts(totals: UsageTotals) {
  // 金额和单价均为十进制字符串，直接展示服务端分币种计算的结果。
  return Object.entries(totals.amounts).map(([currency, amount]) => `${currency} ${amount}`).join(" · ") || "无法估算";
}

function Totals({ totals }: { totals: UsageTotals }) {
  return <div className="ops-totals">
    <strong>{amounts(totals)}</strong>
    <p>逻辑请求 {totals.calls} 次 · 实际尝试 {totals.attempts} 次</p>
    <p>用量完整 {totals.usage_complete}/{totals.attempts} · 可计价 {totals.priced}/{totals.attempts}</p>
    <p className="ops-note">未计价 {totals.unpriced} 次 · 缺用量 {totals.missing_usage} 次 · 缺单价 {totals.missing_price} 次（两项可重叠）</p>
  </div>;
}

export function TodayUsage({ view, day }: { view: OperationsView; day: string }) {
  const params = timeRange(day, day, view.timezone);
  params.set("limit", "1");
  const { data, error } = useOperationsRead<UsagePage>(`/usage?${params}`, view.revision);
  return <section className="ops-section">
    <div className="ops-heading"><h2>今日费用估算</h2>
      <button type="button" onClick={() => view.navigate({ kind: "usage", day })}>查看今日用量</button>
    </div>
    {data ? <>{data.partial && <PartialNotice />}<Totals totals={data.totals} /></> : <ReadState error={error} />}
  </section>;
}

export function Attempts({ attempts, view, link = false }: {
  attempts: Attempt[]; view: OperationsView; link?: boolean;
}) {
  return <div className="ops-rows">
    {attempts.map((item) => <details key={item.attempt_id} className="ops-attempt">
      <summary>
        <span>{item.provider} · {item.routed_model} · {states[item.outcome] || item.outcome}</span>
        <span>{item.amount == null ? "未计价" : `${item.currency} ${item.amount}`}</span>
        <small>{stamp(item.started_at, view.timezone)} · {purposes[item.purpose] || item.purpose}
          {item.embedding_kind && ` · ${label(item.embedding_kind)}`}
          {!item.run_id && " · 独立调用"}{item.batch_index != null && ` · 第 ${item.batch_index + 1} 批`}
          {item.missing_reason && ` · ${label(item.missing_reason)}`}
          {item.unpriced_reason && item.unpriced_reason !== "usage_missing" && ` · ${label(item.unpriced_reason)}`}
        </small>
      </summary>
      <div className="ops-detail">
        <p>逻辑请求 {item.call_id} · 第 {item.ordinal} 次尝试</p>
        <p>尝试编号 {item.attempt_id}{item.ended_at && ` · 结束于 ${stamp(item.ended_at, view.timezone)}`}</p>
        <p>请求模型 {item.requested_model ?? "未知"} · 实际模型 {item.routed_model} · 响应模型 {item.response_model ?? "未知"}</p>
        <p>输入 {item.input_tokens ?? "未知"}（含缓存 {item.cached_input_tokens ?? "未知"}）
          {item.purpose !== "embedding" && ` · 输出 ${item.output_tokens ?? "未知"}`} · 用量来源 {label(item.usage_source)}</p>
        {(item.http_status || item.error_code) && <p>{item.error_code} {item.http_status && `HTTP ${item.http_status}`}</p>}
        {item.unit_rates && <p>单价版本 {item.price_version} · 每百万 Token（{item.currency}）输入 {item.unit_rates.input_per_million}
          {item.unit_rates.cached_per_million != null && ` · 缓存 ${item.unit_rates.cached_per_million}`}
          {item.unit_rates.output_per_million != null && ` · 输出 ${item.unit_rates.output_per_million}`}</p>}
        {link && item.run_id && <div className="ops-actions">
          <button type="button" onClick={() => view.navigate({ kind: "runs", runId: item.run_id! })}>查看运行 {item.run_id}</button>
          {item.root_run_id && <button type="button" onClick={() => view.navigate({ kind: "usage", rootRunId: item.root_run_id! })}>查看根运行用量</button>}
        </div>}
      </div>
    </details>)}
  </div>;
}

export function OperationsUsage({ view, day = "", runId, rootRunId }: {
  view: OperationsView; day?: string; runId?: string; rootRunId?: string;
}) {
  const [defaults] = useState(() => {
    const params = timeRange(day, day, view.timezone);
    if (runId) params.set("run_id", runId);
    if (rootRunId) params.set("root_run_id", rootRunId);
    return params;
  });
  const page = usePagedQuery(defaults);
  const [reset, setReset] = useState<{ filters: URLSearchParams; error?: OperationsError; partial: boolean }>();
  const { filters } = page;
  const group = (filters.get("group_by") ?? "purpose") as Dimension;
  const date = (key: string) => dateTimeInputValue(filters.get(key)!, view.timezone).date;
  const from = filters.has("start") ? date("start") : "";
  const to = filters.has("end") ? addDaysToDateInput(date("end"), -1) : "";
  function drill(value: string) {
    const next = new URLSearchParams(filters);
    if (group === "date") timeRange(value, value, view.timezone).forEach((v, k) => next.set(k, v));
    else {
      if (group === "run_id") next.delete("root_run_id");
      next.set(group, value);
    }
    const following: Record<Dimension, Dimension> = {
      date: "purpose", purpose: "provider", provider: "model", model: "run_id", run_id: "date",
    };
    next.set("group_by", following[group]);
    page.apply(next);
  }
  function discard(error?: OperationsError, partial = false) {
    // 卸载旧查询并清空游标。只有用户重新提交有效筛选后，才允许再次读取。
    const empty = new URLSearchParams();
    page.apply(empty);
    setReset({ filters: empty, error, partial });
  }
  return <>
    <section className="ops-section">
      <h2>用量与费用</h2>
      <form className="ops-filters" key={`${filters}:${reset?.filters === filters}`}
        onSubmit={(event) => { event.preventDefault(); page.submit(event.currentTarget, view.timezone); }}>
        <CommonFilters filters={filters} from={from} to={to} />
        <label>供应商<input name="provider" defaultValue={filters.get("provider") || ""} /></label>
        <label>分组<select name="group_by" defaultValue={group}>
          {Object.entries(groups).map(([key, title]) => <option key={key} value={key}>{title}</option>)}
        </select></label>
        <label>根运行 ID<input name="root_run_id" defaultValue={filters.get("root_run_id") || ""} /></label>
        <label>单运行 ID<input name="run_id" defaultValue={filters.get("run_id") || ""} /></label>
        <div className="ops-actions">
          <button className="primary-button" type="submit">查询用量</button>
          <button type="reset" onClick={() => page.apply(new URLSearchParams())}>清空</button>
        </div>
      </form>
      {page.invalid && <p role="alert" className="ops-warning">{page.invalid}</p>}
      <p className="ops-note">根运行包含已归属的子运行。两种运行 ID 只能选填一种。</p>
    </section>
    {reset?.filters === filters
      ? reset.error ? <ReadState error={reset.error} /> : reset.partial ? <PartialNotice /> : <p>没有符合条件的记录。</p>
      : <UsageResults view={view} page={page} group={group} drill={drill} discard={discard} />}
  </>;
}

function UsageResults({ view, page, group, drill, discard }: {
  view: OperationsView; page: ReturnType<typeof usePagedQuery>; group: Dimension;
  drill: (value: string) => void; discard: (error?: OperationsError, partial?: boolean) => void;
}) {
  const { filters, query } = page;
  const { data, error } = useOperationsRead<UsagePage>(`/usage?${query}`, view.revision);
  const scoped = filters.has("run_id") || filters.has("root_run_id");
  useLayoutEffect(() => {
    // 翻页时服务端按当前可见集合重新定位锚点。首屏的 422 仍保留参数供用户修正。
    if (error?.status === 404 || (error?.status === 422 && query.has("cursor"))) discard(error);
    else if (scoped && data && !data.totals.attempts && !data.totals.calls) discard(undefined, data.partial);
  }, [error, query, scoped, data, discard]);
  return !data ? <ReadState error={error} /> : (
    <>
      <section className="ops-section">
        <h2>筛选范围内的估算</h2>
        {data.partial && <PartialNotice />}
        <Totals totals={data.totals} />
        <p>已知输入 {data.totals.input_tokens ?? "未知"} · 已知输出 {data.totals.output_tokens ?? "未知"} Token</p>
        <p className="ops-note">总计覆盖全部匹配记录。请求按开始日去重，尝试和金额按尝试开始日计入。各组请求数不可相加。</p>
        <p className="ops-note">尝试记录启用时间 {stamp(data.enabled_at, view.timezone)}。此前的报告值请在运行诊断中查看。</p>
        {data.gaps.map((gap, i) => <p className="ops-warning" key={i}>记录缺口 {stamp(gap.started_at, view.timezone)} 至 {stamp(gap.ended_at, view.timezone)} · {label(gap.reason_code)}</p>)}
      </section>
      {data.groups.length > 0 && <section className="ops-section">
        <h2>按{groups[group]}查看</h2>
        <div className="ops-rows">{data.groups.map((row) => {
          const name = row.key === null ? "独立调用" : group === "purpose" ? purposes[row.key] || row.key : row.key;
          return <div className="ops-row" key={row.key ?? ""}>
            <div><strong>{name}</strong><p className="ops-note">{row.calls} 个请求 · {row.attempts} 次尝试 · 用量完整 {row.usage_complete}/{row.attempts} · 可计价 {row.priced}/{row.attempts}</p></div>
            <span>{amounts(row)}</span>
            {row.key !== null && <button type="button" onClick={() => drill(row.key!)} aria-label={`筛选${name}`}>筛选</button>}
          </div>;
        })}</div>
      </section>}
      <section className="ops-section">
        <h2>实际尝试</h2>
        {!data.attempts.length && !data.partial && <p>{data.totals.calls ? "有逻辑请求，没有实际出站尝试。" : "没有符合条件的记录。"}</p>}
        <Attempts attempts={data.attempts} view={view} link />
        <Pager page={page} next={data.next_cursor} />
      </section>
    </>
  );
}
