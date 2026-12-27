import { render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
import { approvalDetailsReady, ToolApprovalSummary, ToolResultView } from "./ToolPresentation";
import type { ToolExecution } from "./types";

const href = "/api/v1/sessions/abc/runs/run-1/sandbox/" + "a".repeat(64);
const tool: ToolExecution = {
  name: "builtin.sandbox.export", call_id: "export", status: "completed", started_at: "", completed_at: "",
  arguments: { filename: "result.csv" }, result: JSON.stringify({ href, path: "result.csv" }), error: "",
};

it("审批明确范围和输出可见性，并保留输入文件名为纯文本", () => {
  const args = { environment: "python", inputs: ["<script>x</script>"], outputs: ["result.csv"] };
  const { rerender } = render(<ToolApprovalSummary tool={{ ...tool, name: "builtin.sandbox.import", arguments: { ...args, return_output: true } }} />);
  expect(screen.getByText(/多次运行 Python/)).toBeTruthy();
  expect(screen.getByText(/可能包含输入内容/)).toBeTruthy();
  expect(screen.getByText(/result.csv/)).toBeTruthy();
  expect(document.querySelector("script")).toBeNull();
  rerender(<ToolApprovalSummary tool={{ ...tool, name: "builtin.sandbox.import", arguments: { ...args, return_output: false } }} />);
  expect(screen.getByText(/仅返回退出码/)).toBeTruthy();
});

it("沙箱详情隐藏时不允许批准，查看环境无需参数", () => {
  for (const action of ["import", "execute", "export"]) {
    const hidden = { ...tool, name: "builtin.sandbox." + action, arguments: {} };
    expect(approvalDetailsReady(hidden)).toBe(false);
    const { unmount } = render(<ToolApprovalSummary tool={hidden} />);
    expect(screen.getByText(/无法批准/)).toBeTruthy();
    unmount();
  }
  expect(approvalDetailsReady({ ...tool, name: "builtin.sandbox.inspect", arguments: {} })).toBe(true);
  expect(approvalDetailsReady(tool)).toBe(true);
});

it("只把成功且属于沙箱下载路由的回执变成链接", () => {
  const { rerender } = render(<ToolResultView tool={tool} />);
  expect(screen.getByRole("link").getAttribute("href")).toBe(href);
  for (const invalid of ["https://example.invalid", "//example.invalid", href + "?other=1", "/admin"]) {
    rerender(<ToolResultView tool={{ ...tool, result: JSON.stringify({ path: "x", href: invalid }) }} />);
    expect(screen.queryByRole("link")).toBeNull();
  }
  rerender(<ToolResultView tool={{ ...tool, status: "failed" }} />);
  expect(screen.queryByRole("link")).toBeNull();
  rerender(<ToolResultView tool={{ ...tool, name: "builtin.sandbox.execute", result: JSON.stringify({ exit_code: 1, stdout: href }) }} />);
  expect(screen.queryByRole("link")).toBeNull();
  expect(screen.getByText(/退出码 1/)).toBeTruthy();
});
