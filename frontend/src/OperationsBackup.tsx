import { desktopLocal } from "./desktop/transport";
import type { BackupStatus, VerifiedBackup } from "./operationsApi";
import { PartialNotice, ReadState, stamp, useOperationsRead, type OperationsView } from "./OperationsShared";

const categories: Record<string, string> = {
  business: "个人事务库", usage: "计量库", assistant_media: "助理媒体库", sessions: "会话", runtime: "运行记录、审批与检查点",
  jobs: "后台工作产物", web: "网页偏好", cards: "角色卡", prices: "价格表", settings: "非秘密配置",
  credentials: "凭据", connector_grants: "连接器授权", desktop_profile: "桌面配置与凭据",
  browser_sessions: "浏览器会话", shared_memory: "共享记忆", remote_services: "外部服务",
  evaluation: "评测库", derived_indexes: "派生索引（需重建）", logs: "日志",
  usage_not_enabled: "备份时尚未启用计量",
};

function category(key: string) {
  return key.startsWith("skills_") ? "用户技能 " + key.slice(7) : categories[key] || key;
}

export function BackupReceipt({ receipt, timezone }: { receipt?: VerifiedBackup | null; timezone: string }) {
  if (!receipt) return <p>最近验证时间未知，暂无可核对的备份回执。</p>;
  return <>
    <p>最近验证于 {stamp(receipt.checked_at, timezone)}</p>
    <p className="ops-note">程序版本 {receipt.program} · 数据版本 {receipt.schema} · {receipt.usage ? "包含计量库" : "未包含计量库"}</p>
  </>;
}

export function OperationsBackup({ view }: { view: OperationsView }) {
  const { data, error } = useOperationsRead<BackupStatus>("/backup-status", view.revision);
  return <>
    <section className="ops-section">
      <h2>备份状态</h2>
      {data ? <>
        {data.partial && <PartialNotice />}
        <BackupReceipt receipt={data.last_verified_backup} timezone={view.timezone} />
        <h3>当前安装应覆盖</h3>
        <p>{data.categories.map(category).join("、") || "覆盖范围未知"}</p>
        <h3>未纳入或需单独准备</h3>
        <p>{data.omissions.map(category).join("、") || "暂无可核对的遗漏项"}</p>
      </> : <ReadState error={error} />}
    </section>
    <OfflineInstructions />
  </>;
}

export function OfflineInstructions() {
  return <section className="ops-section ops-offline">
    <h2>本机离线操作</h2>
    <p>服务无法启动时也能检查配置和存储。请使用与安装版本匹配、已配置依赖的源码目录，在 PowerShell 中操作，替换尖括号中的内容。</p>
    <pre>{String.raw`$env:PYTHONPATH = (Resolve-Path .\src).Path`}</pre>
    <pre>{desktopLocal()
      ? String.raw`.venv\Scripts\python.exe -m dotclaw.operations --config "<资源目录/config.example.yaml>" --desktop-root "<桌面数据目录>" doctor`
      : String.raw`.venv\Scripts\python.exe -m dotclaw.operations --config "<当前配置>" doctor`}</pre>
    <p>后续步骤沿用上面的命令前缀，替换末尾的 <code>doctor</code>。先关闭所有写入进程和自动重启，遇到阻塞或非零退出时立即停止。</p>
    <h3>备份和验证</h3>
    <p>先核对所需空间。备份可能包含消息和工作原文，请使用受限目录，跨设备保存时加密。</p>
    <pre>{`backup inspect
backup create --to "<新目录>"
backup verify --from "<备份>"`}</pre>
    <h3>恢复到隔离副本</h3>
    <p>只使用可信备份。暂存到空目录并核对版本、差异、未完成工作和外部影响。审阅通过后，用本次确认号单独启用。</p>
    <pre>{`restore stage --from "<备份>" --to "<空目录>"
restore review --staged "<副本>"
restore activate --staged "<副本>" --confirm "<确认号>"`}</pre>
    <details>
      <summary>切换中断或需要回退</summary>
      <p>未提交的切换中断后，用 <code>restore recover</code> 撤回。已完成的切换需另行审阅回退，核对新增数据将受到的影响。</p>
      <pre>{`restore review --rollback "<切换号>"
restore rollback --change "<切换号>" --confirm "<确认号>"`}</pre>
    </details>
    <p className="ops-note">启用后由原启动入口重新启动。恢复不会撤销外部操作，请先核对待处理事项与授权。</p>
  </section>;
}
