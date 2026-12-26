import type { ComponentType } from "react";
import type { ToolExecution } from "./types";

/** 只解释账本中的真实操作范围，审批按钮和提交由已有运行控件负责。 */
export function SandboxApprovalSummary({ tool }: { tool: ToolExecution }) {
  const args = tool.arguments;
  if (tool.name !== "builtin.sandbox.import") {
    return <div className="approval-summary"><strong>离线沙箱单次操作 · {tool.name}</strong>
      <pre>{JSON.stringify(args, null, 2)}</pre></div>;
  }
  return <div className="approval-summary">
    <strong>批准本次任务在离线沙箱内多次运行 Python 或 sh</strong>
    <p>环境 {String(args.environment)} · 禁网 · 不提供宿主命令</p>
    <p>只读输入</p><pre>{JSON.stringify(args.inputs, null, 2)}</pre>
    <p>允许取回的文件</p><pre>{JSON.stringify(args.outputs, null, 2)}</pre>
    <p>{args.return_output === true ? "程序输出和错误会返回模型，可能包含输入内容。" : "仅返回退出码，程序输出和错误不返回模型。"}</p>
    <p>镜像和输入版本会在执行前复核。重新导入将销毁旧环境，结果不会覆盖已有文件。</p>
  </div>;
}

function parseResult(text: string): Record<string, unknown> | null {
  try {
    const value: unknown = JSON.parse(text);
    return value && typeof value === "object" ? value as Record<string, unknown> : null;
  } catch { return null; }
}

const downloadRoute = /^\/api\/v1\/sessions\/[a-zA-Z0-9_-]+\/runs\/[a-zA-Z0-9_-]+\/sandbox\/[0-9a-f]{64}$/;

/** 只将受信导出回执渲染成下载链接，程序输出始终按文本处理。 */
export function SandboxResult({ tool, preview: Preview }: {
  tool: ToolExecution;
  preview: ComponentType<{ text: string; label: string }>;
}) {
  if (tool.status !== "completed") {
    return <Preview text={tool.result} label={tool.status === "uncertain" ? "沙箱结果待确认" : "沙箱操作失败"} />;
  }
  const result = parseResult(tool.result);
  if (tool.name === "builtin.sandbox.export" && typeof result?.href === "string" &&
      downloadRoute.test(result.href) && typeof result.path === "string") {
    return <div className="tool-output"><a className="background-receipt-link" href={result.href} download>下载结果 · {result.path}</a>
      <details><summary>查看导出回执</summary><Preview text={tool.result} label="文件版本与大小" /></details></div>;
  }
  if (tool.name === "builtin.sandbox.execute" && typeof result?.exit_code === "number") {
    return <div className="tool-output"><strong>沙箱进程退出码 {result.exit_code}</strong>
      {typeof result.stdout === "string" ? <Preview text={result.stdout} label="标准输出" /> : <p>未授权返回程序输出</p>}
      {typeof result.stderr === "string" && result.stderr && <Preview text={result.stderr} label="标准错误" />}
    </div>;
  }
  const label = tool.name === "builtin.sandbox.inspect" ? "沙箱环境" : tool.name === "builtin.sandbox.import" ? "已授权的任务范围" : "沙箱结果";
  return <Preview text={tool.result} label={label} />;
}
