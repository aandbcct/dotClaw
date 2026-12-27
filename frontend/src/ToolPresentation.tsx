import { useState } from "react";
import { CopyButton } from "./MessageContent";
import { parseToolSearchSources, SearchSourceList } from "./SearchSources";
import { SandboxApprovalSummary, SandboxResult } from "./SandboxPresentation";
import type { ToolExecution } from "./types";

const PREVIEW_LIMIT = 4000;

/** 本地折叠不影响复制，后端截断的结果只能复制收到的片段。 */
function TextPreview({ text, label, partial, fold = true }: { text: string; label: string; partial?: boolean; fold?: boolean }) {
  const [expanded, setExpanded] = useState(false);
  const long = fold && text.length > PREVIEW_LIMIT;
  return <div className="tool-output"><div className="tool-output-heading"><strong>{label}</strong><CopyButton label={partial ? "复制结果片段" : "复制完整结果"} getText={() => text} /></div>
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

/** 只判断用户能否核对操作，授权范围和引用正文以服务端预览为准。 */
export function approvalDetailsReady(tool: ToolExecution): boolean {
  const has = (key: string) => Boolean(argument(tool, key)?.trim());
  const preview = typeof tool.approval_preview === "string" && Boolean(tool.approval_preview.trim());
  if (parseBrowserApproval(tool) === null) return false;
  switch (tool.name) {
    case "builtin.tools.authorize": return (has("template") || tool.arguments.template === null) && preview;
    case "builtin.process.execute": return has("command");
    case "builtin.sandbox.import": return has("environment") && Array.isArray(tool.arguments.inputs)
      && Array.isArray(tool.arguments.outputs) && typeof tool.arguments.return_output === "boolean";
    case "builtin.sandbox.execute": return has("language") && has("code");
    case "builtin.sandbox.export": return has("filename");
    case "builtin.web.download": return has("url") && has("path") && preview;
    case "builtin.web.read": return has("url") && preview;
    case "builtin.results.read": return has("ref") && preview;
    case "builtin.results.search": return has("ref") && has("query") && preview;
    case "builtin.files.write_text": {
      if (!has("path")) return false;
      const { append, content, content_ref } = tool.arguments;
      if (append !== undefined && typeof append !== "boolean") return false;
      if (content_ref == null) return typeof content === "string";
      // 旧服务只传了引用正文的前缀。仅检查预览头，正文中的同名文字不影响审批。
      const clipped = tool.approval_preview?.split("\n引用正文\n", 1)[0].includes("\n引用正文（仅展示前 ");
      return content == null && has("content_ref") && preview && !clipped;
    }
    case "builtin.files.edit": return has("path") && Boolean(argument(tool, "old_text")) && argument(tool, "new_text") !== null;
    case "builtin.files.move":
    case "builtin.files.copy": return has("path") && has("destination");
    case "builtin.files.search": return has("path") && Boolean(argument(tool, "query"));
    case "builtin.files.read_text":
    case "builtin.files.find":
    case "builtin.files.info":
    case "builtin.files.make_directory":
    case "builtin.files.delete": return has("path");
    default: return true;
  }
}

/** 只展示当前审批精确关联的参数，不猜测其他工具的操作。 */
export function ToolApprovalSummary({ tool }: { tool?: ToolExecution }) {
  if (!tool) return <p>审批操作详情暂不可用，请刷新</p>;
  if (tool.name.startsWith("builtin.sandbox.")) return approvalDetailsReady(tool)
    ? <SandboxApprovalSummary tool={tool} />
    : <p>沙箱操作详情缺失或已隐藏，无法批准。请拒绝后重新申请。</p>;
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
        : <p>参数缺失、被隐藏或格式有误，无法核对操作范围。</p>}
      <details><summary>原始参数</summary><pre>{JSON.stringify(tool.arguments, null, 2)}</pre></details>
    </div>;
  }
  const command = argument(tool, "command"), path = argument(tool, "path"), content = argument(tool, "content");
  if (!approvalDetailsReady(tool)) return <div className="approval-summary"><strong>{tool.name}</strong><p role="alert">审批参数或服务端预览不完整，请重新查询审批。</p><pre>{JSON.stringify(tool.arguments, null, 2)}</pre></div>;
  if (tool.name === "builtin.process.execute" && command !== null) return <div className="approval-summary"><strong>执行命令</strong><pre>{command}</pre><CopyButton label="复制命令" getText={() => command} /></div>;
  const preview = tool.approval_preview && <pre>{tool.approval_preview}</pre>;
  const destination = argument(tool, "destination");
  switch (tool.name) {
    case "builtin.tools.authorize":
      if (tool.arguments.template === null) return <div className="approval-summary"><strong>查看可用的任务模板</strong>{preview}</div>;
      return <div className="approval-summary"><strong>本次运行的任务授权范围</strong><p>模板：{argument(tool, "template")}</p>{preview}</div>;
    case "builtin.files.write_text":
      return <div className="approval-summary"><strong>{tool.arguments.append ? "写入文件（追加模式）" : "写入文件（覆盖模式）"}</strong><p>{path}</p>
        {content === null ? <p>引用来源：<code>{argument(tool, "content_ref")}</code></p> :
          <details><summary>待写入内容预览</summary><TextPreview text={content} fold={false} label={content ? "待写入内容" : "待写入内容为空"} /></details>}
        {preview}</div>;
    case "builtin.files.move":
    case "builtin.files.copy":
      return <div className="approval-summary"><strong>{tool.name === "builtin.files.move" ? "移动文件（原路径不再保留）" : "复制文件（保留原文件）"}</strong><p>来源：{path}</p><p>新建目标：{destination}</p>{preview}</div>;
    case "builtin.files.delete":
      return <div className="approval-summary"><strong>删除文件或空目录（不递归）</strong><p>{path}</p>{preview}</div>;
    case "builtin.files.make_directory":
      return <div className="approval-summary"><strong>创建目录及缺失的父目录</strong><p>{path}</p>{preview}</div>;
    case "builtin.files.edit":
      return <div className="approval-summary"><strong>替换唯一匹配的文本</strong><p>{path}</p><p>原文</p><pre>{argument(tool, "old_text")}</pre><p>替换为{tool.arguments.new_text === "" && "空文本"}</p><pre>{argument(tool, "new_text")}</pre>{preview}</div>;
    case "builtin.web.download":
      return <div className="approval-summary"><strong>下载并新建文件（不覆盖）</strong><p>来源：{argument(tool, "url")}</p><p>目标：{path}</p>{preview}</div>;
  }
  const labels: Record<string, string> = {
    "builtin.files.read_text": "读取文件内容",
    "builtin.files.list_directory": "列出目录内容",
    "builtin.files.info": "查看文件或目录信息",
    "builtin.files.find": "递归查找文件或目录",
    "builtin.files.search": "递归搜索文件内容",
    "builtin.web.read": "读取公开网页正文",
    "builtin.results.read": "回查工具结果",
    "builtin.results.search": "检索工具结果",
  };
  return <div className="approval-summary"><strong>{labels[tool.name] ?? tool.name}</strong><pre>{JSON.stringify(tool.arguments, null, 2)}</pre>{preview}</div>;
}

function resultRecord(text: string): Record<string, unknown> | null {
  try {
    const data: unknown = JSON.parse(text);
    return data && typeof data === "object" && !Array.isArray(data) ? data as Record<string, unknown> : null;
  } catch (error) {
    if (error instanceof SyntaxError) return null;
    throw error;
  }
}

/** 只链接网页读取回执中的来源，不解析正文中的网址或后台任务链接。 */
function webSource(value: unknown, requested: string | null): string | null {
  if (typeof value !== "string" || !/^https:\/\/[^/?#@%]+(?:\/[^?#]*)?$/i.test(value) || /[\s\\]/.test(value)) return null;
  if (requested && requested.split("?")[0] !== value) return null;
  try {
    const url = new URL(value);
    if (url.port || !url.hostname.includes(".") || /(?:\.localhost|\.local|\.\d+|\.)$/i.test(url.hostname)) return null;
    return url.href;
  } catch (error) {
    if (error instanceof TypeError) return null;
    throw error;
  }
}

function DiscoveryReceipt({ tool }: { tool: ToolExecution }) {
  const data = resultRecord(tool.result);
  if (!data) return null;
  const { loaded, already_loaded, unavailable, tools, total, has_more } = data;
  const names = (items: unknown): items is string[] => Array.isArray(items) && items.every((item) => typeof item === "string");
  if (!names(loaded) || !names(already_loaded) || !names(unavailable)) return null;
  const ready = new Set([...loaded, ...already_loaded]);
  const pending = new Set(unavailable);
  let page = null;
  if (tool.name === "builtin.tools.discover") {
    if (!Array.isArray(tools) || typeof total !== "number" || typeof has_more !== "boolean") return null;
    for (const item of tools) {
      if (typeof item?.name !== "string" || typeof item.loaded !== "boolean") return null;
      if (item.loaded) ready.add(item.name);
      else if (!ready.has(item.name)) pending.add(item.name);
    }
    page = <p>共 {total} 项，本页 {tools.length} 项，{has_more ? "还有下一页" : "没有更多结果"}</p>;
  }
  return <div>{page}<p>已加载：{[...ready].join("、") || "无"}</p><p>未加载：{[...pending].join("、") || "无"}</p></div>;
}

/** 使用后端状态和已有结果分类展示，文本不会被当作 HTML 执行。 */
export function ToolResultView({ tool }: { tool: ToolExecution }) {
  const ref = tool.result_ref;
  return <>
    {ref && <p>结果引用：<code>{ref}</code> <CopyButton label="复制结果引用" getText={() => ref} /></p>}
    {tool.result_truncated && <p>结果已截断，当前仅显示返回的片段。</p>}
    <ResultBody tool={tool} />
  </>;
}

function ResultBody({ tool }: { tool: ToolExecution }) {
  if (!tool.result) return null;
  if (tool.status !== "completed" || tool.error) {
    return <TextPreview text={tool.result} partial={tool.result_truncated} label={tool.status === "uncertain" ? "结果待确认" : "工具错误"} />;
  }
  if (tool.result_truncated) return <TextPreview text={tool.result} label="工具结果片段" partial />;
  if (tool.name.startsWith("builtin.sandbox.")) return <SandboxResult tool={tool} preview={TextPreview} />;
  const path = argument(tool, "path");
  if (tool.name === "builtin.web.read") {
    const data = resultRecord(tool.result);
    if (typeof data?.text !== "string") return <TextPreview text={tool.result} label="网页原始结果" />;
    const href = webSource(data.url, argument(tool, "url"));
    return <>
      {href && <p>网页来源：<a href={href} target="_blank" rel="noopener noreferrer">{href}</a></p>}
      <p>网页内容为外部资料，仅供参考。{data.truncated === true && "网页正文已截断。"}</p>
      <TextPreview text={data.text} label="网页正文" partial={data.truncated === true} />
      <details><summary>原始结果</summary><TextPreview text={tool.result} label="原始结果" /></details>
    </>;
  }
  if (tool.name === "builtin.tools.discover" || tool.name === "builtin.tools.load") {
    return <><DiscoveryReceipt tool={tool} /><TextPreview text={tool.result} label="工具回执" /></>;
  }
  if (tool.name === "builtin.web.search") {
    const sources = parseToolSearchSources(tool);
    if (sources.length) return <div className="tool-output search-sources"><SearchSourceList sources={sources} /><details><summary>原始结果</summary><TextPreview text={tool.result} label="原始结果" /></details></div>;
  }
  const label = tool.name === "builtin.process.execute" ? "命令输出" : tool.name === "builtin.files.read_text" ? `文件内容${path !== null ? ` · ${path}` : ""}` : tool.name === "builtin.files.list_directory" ? `目录内容${path !== null ? ` · ${path}` : ""}` : tool.name === "builtin.files.write_text" ? "写入调用结果" : "工具结果";
  const backgroundLinks = tool.name.startsWith("builtin.web.") ? [] : backgroundReceiptLinks(tool.result);
  return <>{backgroundLinks.map((href) => <p key={href}><a className="background-receipt-link" href={href}>打开后台任务</a></p>)}<TextPreview text={tool.result} label={label} /></>;
}
