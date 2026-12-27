import { useCallback, useEffect, useState } from "react";
import { localOperations, OperationsError, type Health, type OpenTarget, type OperationsPage } from "./operationsApi";
import { OfflineInstructions, OperationsBackup } from "./OperationsBackup";
import { IncidentDetail, OperationsHealth } from "./OperationsHealth";
import { OperationsRuns } from "./OperationsRuns";
import { DenyOperations, ReadState, stamp, useOperationsRead, type OperationsView } from "./OperationsShared";
import { OperationsUsage } from "./OperationsUsage";
import "./operations-workspace.css";

interface WorkspaceProps {
  onOpenNavigation: () => void;
  onOpenTarget: OpenTarget;
  initialPage?: OperationsPage;
  connectionKey?: string;
}

const tabs = [
  { kind: "health", title: "概览" }, { kind: "runs", title: "运行诊断" },
  { kind: "usage", title: "用量与费用" }, { kind: "backup", title: "备份与恢复" },
] as const;

export function OperationsWorkspace(props: WorkspaceProps) {
  if (!localOperations()) return null;
  return <Session key={props.connectionKey} {...props} />;
}

function Session({ onOpenNavigation, onOpenTarget, initialPage }: WorkspaceProps) {
  const [denied, setDenied] = useState(false);
  const deny = useCallback(() => setDenied(true), []);
  return <section className="ops-workspace" aria-label="运行维护">
    <DenyOperations.Provider value={deny}>
      <div className="ops-content">
        <header className="ops-header">
          <button type="button" className="menu-button" aria-label="打开导航" onClick={onOpenNavigation}>☰</button>
          <h1>运行维护</h1>
        </header>
        {denied ? <ReadState error={new OperationsError(403)} />
          : <Monitor initialPage={initialPage} onOpenTarget={onOpenTarget} />}
      </div>
    </DenyOperations.Provider>
  </section>;
}

function Monitor({ initialPage, onOpenTarget }: Pick<WorkspaceProps, "initialPage" | "onOpenTarget">) {
  const [entry, setEntry] = useState(initialPage);
  const [revision, setRevision] = useState(0);
  const [lastCheck, setLastCheck] = useState("");
  const { data: health, error, revision: observedRevision } = useOperationsRead<Health>("/health", revision);
  const [stale, setStale] = useState(false);
  useEffect(() => {
    function refreshVisible() {
      if (!document.hidden) setRevision((n) => n + 1);
    }
    const interval = window.setInterval(refreshVisible, 15_000);
    document.addEventListener("visibilitychange", refreshVisible);
    return () => {
      window.clearInterval(interval);
      document.removeEventListener("visibilitychange", refreshVisible);
    };
  }, []);
  useEffect(() => {
    if (!health) return;
    setLastCheck(stamp(health.observed_at, health.timezone));
    // 首次定位的 ID 只用于当前代次。更换宿主时从概览重新开始。
    setEntry(undefined);
    const remaining = Date.parse(health.observed_at) + 45_001 - Date.now();
    setStale(remaining <= 0);
    if (remaining > 0) {
      const timer = window.setTimeout(() => setStale(true), remaining);
      return () => window.clearTimeout(timer);
    }
  }, [health]);

  return <>
    <div className="ops-heading ops-observation">
      <span>{health ? `检查于 ${stamp(health.observed_at, health.timezone)} · ${health.timezone}`
        : lastCheck ? `上次检查 ${lastCheck}（已过期）` : "本机工作台"}</span>
      <button type="button" onClick={() => setRevision((n) => n + 1)}>刷新维护状态</button>
    </div>
    {!health ? <>
      <ReadState error={error} />
      {error && <OfflineInstructions />}
    </> : <>
      {stale && <p className="ops-warning" role="alert">检查已中断，当前结果已过期。</p>}
      <Pages key={health.generation} initialPage={entry} health={health} revision={observedRevision} onOpenTarget={onOpenTarget} />
    </>}
  </>;
}

function Pages({ initialPage, health, revision, onOpenTarget }: Pick<WorkspaceProps, "initialPage" | "onOpenTarget"> & {
  health: Health; revision: number;
}) {
  const [page, navigate] = useState<OperationsPage>(initialPage ?? { kind: "health" });
  const view: OperationsView = {
    timezone: health.timezone, revision, navigate,
    openTarget(target) {
      if (target !== "sources" && target.kind === "run") navigate({ kind: "runs", runId: target.id });
      else onOpenTarget(target);
    },
  };
  const active = page.kind === "incident" ? "health" : page.kind;
  return <>
    <nav className="ops-tabs" aria-label="运行维护页面">
      {tabs.map((tab) => <button type="button" key={tab.kind} aria-pressed={active === tab.kind}
        onClick={() => navigate({ kind: tab.kind })}>{tab.title}</button>)}
    </nav>
    {page.kind === "health" && <OperationsHealth health={health} view={view} />}
    {page.kind === "incident" && <IncidentDetail id={page.id} view={view} />}
    {page.kind === "runs" && <OperationsRuns key={page.runId ?? ""} initialRun={page.runId} view={view} />}
    {page.kind === "usage" && <OperationsUsage key={JSON.stringify(page)} view={view}
      day={page.day} runId={page.runId} rootRunId={page.rootRunId} />}
    {page.kind === "backup" && <OperationsBackup view={view} />}
  </>;
}
