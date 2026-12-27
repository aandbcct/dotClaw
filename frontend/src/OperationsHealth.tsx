import type { Health, HealthCheck, Incident } from "./operationsApi";
import { BackupReceipt } from "./OperationsBackup";
import { PartialNotice, ReadState, purposes, stamp, useOperationsRead, type OperationsView } from "./OperationsShared";
import { TodayUsage } from "./OperationsUsage";
import { dateTimeInputValue } from "./reminderTime";

const components: Record<string, string> = {
  scheduler: "周期调度", collector: "采集唤醒", reminders: "提醒扫描", background: "后台推进",
  followup: "跟进唤醒", followup_cycle: "跟进检查", followup_decision: "跟进判断",
  assistant: "助理接入", history: "历史整理", history_queue: "历史积压与索引",
  source: "来源采集", delivery: "系统通知投递", usage: "用量记录", business: "业务存储", model: "模型可用性",
  service: "服务入口", patrol: "维护巡检", notification: "站内告警", storage: "数据完整性",
  runtime: "运行目录", disk: "磁盘空间", memory: "共享记忆", mcp: "外部工具", connectors: "连接器",
};
const labels = { abnormal: "异常", unknown: "未知", disabled: "已停用", ok: "正常" };
const incidentStates = { active: "持续中", stopped: "已停止关注", resolved: "已恢复" };
const component = (key: string) => components[key] || key;

function Check({ check, view }: { check: HealthCheck; view: OperationsView }) {
  const { timezone } = view;
  return <article className="ops-check">
    <div className="ops-heading">
      <h3><span className={`ops-state ops-state--${check.state}`}>{labels[check.state]}</span>
        {component(check.component)}{check.purpose && ` · ${purposes[check.purpose] || check.purpose}`}
      </h3>
      {check.target && <button type="button" onClick={() => view.openTarget(check.target!)}>
        {check.target === "sources" ? "查看来源采集" : "返回原处理入口"}
      </button>}
    </div>
    <p>{check.impact}{check.free_bytes != null && ` · ${(check.free_bytes / 1024 ** 3).toFixed(2)} GiB`}</p>
    {check.pending != null && <p>待整理 {check.pending} · 失败批次 {check.failed ?? "未知"} · 索引失败 {check.index_failed_count ?? "未知"}</p>}
    {check.component === "delivery" && check.failed != null && <p>历史投递失败 {check.failed} 次</p>}
    {check.interval != null && <p>采集间隔 {check.interval} 秒 · 下次到期 {stamp(check.next_due, timezone)}
      {check.gap ? " · 历史采集有缺口" : ""} · 覆盖起点 {stamp(check.coverage_from, timezone)}</p>}
    <p className="ops-note">{check.since && `开始 ${stamp(check.since, timezone)} · `}
      {check.state !== "disabled" && <>最近成功 {stamp(check.last_success_at, timezone)} · 最后证据 {stamp(check.evidence_at, timezone)} · </>}
      {check.reason_code}</p>
  </article>;
}

export function OperationsHealth({ health, view }: { health: Health; view: OperationsView }) {
  const normal = health.checks.filter((check) => check.state === "ok");
  const others = (["abnormal", "unknown", "disabled"] as const).flatMap((state) => health.checks.filter((check) => check.state === state));
  return <>
    {health.partial && <PartialNotice />}
    {health.active_incidents.length > 0 && <section className="ops-section">
      <h2>持续故障</h2>
      <div className="ops-rows">{health.active_incidents.map((item) =>
        <button type="button" className="ops-row" key={item.notification_id}
          onClick={() => view.navigate({ kind: "incident", id: item.notification_id })}>
          <div><strong>{component(item.component)}</strong><p>{item.impact}</p></div>
          <span className="ops-note">告警于 {stamp(item.opened_at, view.timezone)}</span>
          <span>查看详情 ›</span>
        </button>)}</div>
    </section>}
    <section className="ops-section">
      <h2>健康检查</h2>
      {!health.checks.length && !health.partial && <p>暂无可核对的检查记录。</p>}
      {others.map((check, i) => <Check key={i} check={check} view={view} />)}
      {normal.length > 0 && <details className="ops-normal">
        <summary>正常项（{normal.length}）</summary>
        {normal.map((check, i) => <Check key={i} check={check} view={view} />)}
      </details>}
    </section>
    <TodayUsage view={view} day={dateTimeInputValue(health.observed_at, health.timezone).date} />
    <section className="ops-section">
      <div className="ops-heading"><h2>最近验证的备份</h2>
        <button type="button" onClick={() => view.navigate({ kind: "backup" })}>查看覆盖与离线指引</button>
      </div>
      <BackupReceipt receipt={health.last_verified_backup} timezone={view.timezone} />
    </section>
  </>;
}

export function IncidentDetail({ id, view }: { id: number; view: OperationsView }) {
  const { data, error } = useOperationsRead<Incident>(`/incidents/${id}`, view.revision);
  const time = (value?: string | null) => stamp(value, view.timezone);
  return <>
    <button type="button" className="ops-back" onClick={() => view.navigate({ kind: "health" })}>← 返回概览</button>
    {!data ? <ReadState error={error} /> : <section className="ops-section">
      <h2>{component(data.component)} · {incidentStates[data.state]}</h2>
      <p>{data.impact}</p>
      {data.affected.length > 0 && <p>受影响环节 · {data.affected.map(component).join("、")}</p>}
      <dl className="ops-facts">
        <dt>首次发现</dt><dd>{time(data.first_seen_at)}</dd>
        <dt>发出告警</dt><dd>{time(data.opened_at)}</dd>
        <dt>最后证据</dt><dd>{time(data.last_seen_at)}</dd>
        <dt>原因码</dt><dd>{data.reason_code}</dd>
        {data.state !== "active" && <>
          <dt>{data.state === "stopped" ? "停止关注" : "恢复时间"}</dt><dd>{time(data.resolved_at)}</dd>
          <dt>结束原因</dt><dd>{data.close_reason ?? "未知"}</dd>
        </>}
      </dl>
      {data.state === "stopped" && <p>已停止监测这次故障，尚无恢复结论。</p>}
      {data.coverage && <>
        <h3>来源采集覆盖</h3>
        <p className="ops-warning">{data.coverage.state === "gap" ? "历史采集有明确缺口。" : "历史采集连续性未知。"}</p>
        <p>故障前最后成功 {time(data.coverage.last_success_at)}</p>
        <p>原覆盖起点 {time(data.coverage.coverage_from)} · 恢复后覆盖起点 {time(data.coverage.resumed_from)}</p>
      </>}
      {data.target && <button type="button" onClick={() => view.openTarget(data.target!)}>返回原处理入口</button>}
    </section>}
  </>;
}
