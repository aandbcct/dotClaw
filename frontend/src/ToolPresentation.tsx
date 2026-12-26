import { useState } from "react";
import { CopyButton } from "./MessageContent";
import { parseToolSearchSources, SearchSourceList } from "./SearchSources";
import { SandboxApprovalSummary, SandboxResult } from "./SandboxPresentation";
import type { ToolExecution } from "./types";

const PREVIEW_LIMIT = 4000;

/** 只裁剪当前展示，不修改结果；复制始终使用完整原文。 */
function TextPreview({ text, label }: { text: string; label: string }) {
  const [expanded, setExpanded] = useState(false);
  const long = text.length > PREVIEW_LIMIT;
  return <div className="tool-output"><div className="tool-output-heading"><strong>{label}</strong><CopyButton label="复制完整结果" getText={() => text} /></div>
    <pre>{long && !expanded ? text.slice(0, PREVIEW_LIMIT) : text}</pre>
    {long && <div className="tool-preview-actions"><span>{expanded ? `共 ${text.length} 字符` : `已截断展示前 ${PREVIEW_LIMIT} 字符，共 ${text.length} 字符`}</span><button type="button" onClick={() => setExpanded(!expanded)}>{expanded ? "收起" : "展开全部"}</button></div>}
  </div>;
}
function argument(tool: ToolExecution, key: string): string | null {
  const value = tool.arguments?.[key];
  return typeof value === "string" ? value : null;
}

function backgroundReceiptLinks(text: string): string[] {
  try {
    const value: unknown = JSON.parse(text);
    if (!value || typeof value !== "object") return [];
    const record = value as Record<string, unknown>;
    const refs = Array.isArray(record.background_job_refs) ? record.background_job_refs : [];
    const candidates = [record, ...(record.data && typeof record.data === "object" ? [record.data as Record<string, unknown>] : []), ...refs];
    return [...new Set(candidates.flatMap((candidate) => {
      if (!candidate || typeof candidate !== "object" || typeof (candidate as Record<string, unknown>).href !== "string") return [];
      const href = (candidate as Record<string, string>).href;
      const url = new URL(href, window.location.origin);
      if (url.origin !== window.location.origin) return [];
      if (url.searchParams.get("workspace") === "background" && url.searchParams.has("job")) return [`${url.pathname}${url.search}`];
      const match = /^\/background\/jobs\/([^/]+)$/.exec(url.pathname);
      if (!match) return [];
      const jobId = decodeURIComponent(match[1]);
      return [`/?${new URLSearchParams({ workspace: "background", job: jobId })}`];
    }))];
  } catch { return []; }
}

/** 非浏览器审批返回 undefined，浏览器参数无法核对时返回 null。 */
export function parseBrowserApproval(tool?: ToolExecution) {
  if (tool?.name !== "builtin.browser.authorize" && tool?.name !== "builtin.browser.confirm") return undefined;
  const batch = tool.name === "builtin.browser.authorize";
  const args = tool.arguments;
  const validText = (value: unknown, max = 512): value is string =>
    typeof value === "string" && !!value.trim() && [...value].length <= max;
  if (!validText(args?.site) || !validText(args.action) || !validText(args.revision, 128) || Object.keys(args).length !== 5) return null;
  const targets = batch ? args.targets : [args];
  if (!Array.isArray(targets) || !targets.length || targets.length > 100) return null;
  const limit = batch ? args.limit : null;
  if (batch && (typeof limit !== "number" || !Number.isInteger(limit) || limit < 1 || limit > targets.length)) return null;
  const ids = new Set<string>();
  for (const target of targets) {
    if (!validText(target?.target_id) || !validText(target.summary) || ids.has(target.target_id) ||
        (batch && Object.keys(target).length !== 2)) return null;
    ids.add(target.target_id);
  }
  return { site: args.site, action: args.action, revision: args.revision, targets, limit: typeof limit === "number" ? limit : null };
}

/** 只展示当前审批精确关联的参数，不猜测其他工具的操作。 */
export function ToolApprovalSummary({ tool }: { tool?: ToolExecution }) {
  if (!tool) return <p>审批操作详情暂不可用，请刷新</p>;
  if (tool.name.startsWith("builtin.sandbox.")) return <SandboxApprovalSummary tool={tool} />;
  const browser = parseBrowserApproval(tool);
  if (browser !== undefined) {
    const batch = tool.name === "builtin.browser.authorize";
    return <div className="approval-summary">
      <strong>{batch ? "浏览器批量授权" : "浏览器单次高影响操作"}（尚未批准）</strong>
      <p>仅限本次任务的当前浏览器会话，{batch ? "仅适用于下列对象。" : "仅限本次操作，每次均需审批。"}</p>
      {browser
        ? <><p>站点：{browser.site} · 动作：{browser.action} · 页面版本：{browser.revision}</p>
          {batch && <><p>对象数量：{browser.targets.length}</p><p>申请额度：最多 {browser.limit} 次</p></>}
          {browser.targets.map((target) => <p key={target.target_id}>对象编号：{target.target_id} · 摘要：{target.summary}</p>)}</>
        : <p>参数缺失或格式有误，无法核对操作范围。</p>}
      <details><summary>原始参数</summary><pre>{JSON.stringify(tool.arguments, null, 2)}</pre></details>
    </div>;
  }
  const command = argument(tool, "command"), path = argument(tool, "path"), content = argument(tool, "content");
  if (tool.name === "builtin.process.execute" && command !== null) return <div className="approval-summary"><strong>执行命令</strong><pre>{command}</pre><CopyButton label="复制命令" getText={() => command} /></div>;
  if (tool.name === "builtin.files.write_text" && path !== null && content !== null) return <div className="approval-summary"><strong>写入文件（覆盖模式）</strong><p>{path}</p><details><summary>待写入内容预览</summary><TextPreview text={content} label="待写入内容" /></details></div>;
  return <div className="approval-summary"><strong>{tool.name}</strong><pre>{JSON.stringify(tool.arguments, null, 2)}</pre></div>;
}

/** 使用后端状态和已有结果分类展示，文本不会被当作 HTML 执行。 */
export function ToolResultView({ tool }: { tool: ToolExecution }) {
  if (!tool.result) return null;
  if (tool.name.startsWith("builtin.sandbox.")) return <SandboxResult tool={tool} preview={TextPreview} />;
  if (tool.status !== "completed") {
    return <TextPreview text={tool.result} label={tool.status === "uncertain" ? "结果待确认" : "工具错误"} />;
  }
  const path = argument(tool, "path");
  if (tool.name === "builtin.web.search") {
    const sources = parseToolSearchSources(tool);
    if (sources.length) return <div className="tool-output search-sources"><SearchSourceList sources={sources} /><details><summary>原始结果</summary><TextPreview text={tool.result} label="原始结果" /></details></div>;
  }
  const label = tool.name === "builtin.process.execute" ? "命令输出" : tool.name === "builtin.files.read_text" ? `文件内容${path !== null ? ` · ${path}` : ""}` : tool.name === "builtin.files.list_directory" ? `目录内容${path !== null ? ` · ${path}` : ""}` : tool.name === "builtin.files.write_text" ? "写入调用结果" : "工具结果";
  const backgroundLinks = backgroundReceiptLinks(tool.result);
  return <>{backgroundLinks.map((href) => <p key={href}><a className="background-receipt-link" href={href}>打开后台任务</a></p>)}<TextPreview text={tool.result} label={label} /></>;
}
