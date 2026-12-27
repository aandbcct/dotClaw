import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it } from "vitest";
import { approvalDetailsReady, ToolApprovalSummary, ToolResultView } from "./ToolPresentation";
import { parseToolSearchSources } from "./SearchSources";
import type { ToolExecution } from "./types";

const tool: ToolExecution = { call_id: "c", name: "builtin.process.execute", arguments: { command: "echo 示例命令" }, result: "示例输出", error: "", status: "completed", started_at: "", completed_at: "" };

it("命令审批完整展示并复制，覆盖写入直接展示路径及可折叠内容", async () => {
  const user = userEvent.setup();
  const command = "echo 不执行的假命令 " + "x".repeat(4100);
  const { rerender } = render(<ToolApprovalSummary tool={{ ...tool, arguments: { command } }} />);
  expect(screen.getByText(command)).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "复制命令" }));
  expect(await navigator.clipboard.readText()).toBe(command);
  rerender(<ToolApprovalSummary tool={{ ...tool, name: "builtin.files.write_text", arguments: { path: "demo.md", content: "<script>不会执行</script>" } }} />);
  expect(screen.getByText("写入文件（覆盖模式）")).toBeTruthy();
  expect(screen.getByText("demo.md")).toBeTruthy();
  expect(screen.getByText("待写入内容预览").closest("details")?.open).toBe(false);
  await user.click(screen.getByText("待写入内容预览"));
  expect(screen.getByText("<script>不会执行</script>")).toBeTruthy();
  expect(document.querySelector("script")).toBeNull();
});

it("写入审批可直接检查长正文末尾，旧版截短的引用预览不能批准", async () => {
  const content = "正文".repeat(2100) + "待核对的最后一行";
  const pending = { ...tool, name: "builtin.files.write_text", arguments: { path: "demo", content_ref: "run:call" } };
  const clipped = "拟写 SHA256 abc\n引用正文（仅展示前 4000 字，共 4208 字）\n" + content.slice(0, 4000);
  expect(approvalDetailsReady({ ...pending, approval_preview: clipped })).toBe(false);
  const full = "拟写 SHA256 abc\n引用正文\n" + content;
  expect(approvalDetailsReady({ ...pending, approval_preview: full })).toBe(true);
  const { rerender } = render(<ToolApprovalSummary tool={{ ...pending, approval_preview: full }} />);
  expect(document.querySelector("pre")?.textContent).toBe(full);
  rerender(<ToolApprovalSummary tool={{ ...pending, arguments: { path: "demo", content } }} />);
  await userEvent.setup().click(screen.getByText("待写入内容预览"));
  expect(document.querySelector("pre")?.textContent).toBe(content);
});

it("长结果截断仅影响展示，展开和复制保留完整文本", async () => {
  const user = userEvent.setup(), result = "正文".repeat(2100) + "END";
  render(<ToolResultView tool={{ ...tool, result }} />);
  expect(screen.getByText(/已截断展示前 4000 字符/)).toBeTruthy();
  expect(document.querySelector("pre")?.textContent?.length).toBe(4000);
  await user.click(screen.getByRole("button", { name: "复制完整结果" }));
  expect(await navigator.clipboard.readText()).toBe(result);
  await user.click(screen.getByRole("button", { name: "展开全部" }));
  expect(document.querySelector("pre")?.textContent).toBe(result);
  await user.click(screen.getByRole("button", { name: "收起" }));
  expect(document.querySelector("pre")?.textContent?.length).toBe(4000);
});

it.each(["builtin.files.read_text", "builtin.files.list_directory", "builtin.files.write_text", "unknown.tool"])("%s 内容只作纯文本，保留原有结果，不猜测业务成功", (name) => {
  render(<ToolResultView tool={{ ...tool, name, arguments: { path: "demo" }, result: '<img src="x" onerror="alert(1)">\nERROR: 假错误文本' }} />);
  expect(document.querySelector("img")).toBeNull();
  expect(document.querySelector("pre")?.textContent).toContain("onerror");
  expect(screen.queryByText("原始结果", { exact: true })).toBeNull();
  expect(screen.queryByText(/退出码|执行成功/)).toBeNull();
});

it("搜索复用安全来源解析，保留原始结果；异常结果回退纯文本", () => {
  const search = { ...tool, name: "builtin.web.search", result: JSON.stringify({ results: [
    { title: "安全来源", url: "https://example.org/doc", snippet: "示例" },
    { title: "重复", url: "https://example.org/doc" },
    { title: "禁止", url: "javascript:alert(1)" },
    { title: "凭据", url: "https://user:password@example.org/" },
  ] }) };
  const { rerender } = render(<ToolResultView tool={search} />);
  expect(screen.getAllByRole("link")).toHaveLength(1);
  expect(screen.getByRole("link").getAttribute("rel")).toBe("noopener noreferrer");
  expect(screen.getByText("原始结果", { exact: true, selector: "summary" }).closest("details")?.open).toBe(false);
  expect(parseToolSearchSources({ ...search, status: "failed" })).toEqual([]);
  rerender(<ToolResultView tool={{ ...search, result: "不是 JSON 的原始内容" }} />);
  expect(screen.getByText("不是 JSON 的原始内容")).toBeTruthy();
  expect(screen.queryByRole("link")).toBeNull();
});

it("审批参数类型不匹配回退原始参数，缺失工具不猜测", () => {
  const { rerender } = render(<ToolApprovalSummary tool={{ ...tool, arguments: { command: 123 } }} />);
  expect(screen.getByText(/"command": 123/)).toBeTruthy();
  rerender(<ToolApprovalSummary />);
  expect(screen.getByText("审批操作详情暂不可用，请刷新")).toBeTruthy();
});

it("复制后端引用，截断结果不标作完整原文", async () => {
  const user = userEvent.setup();
  const result = { ...tool, result_ref: "run/call", result_truncated: true, result: "片段" };
  const { rerender } = render(<ToolResultView tool={result} />);
  expect(screen.getByText(/结果已截断/)).toBeTruthy();
  expect(screen.queryByRole("button", { name: "复制完整结果" })).toBeNull();
  await user.click(screen.getByRole("button", { name: "复制结果片段" }));
  expect(await navigator.clipboard.readText()).toBe("片段");
  rerender(<ToolResultView tool={{ ...result, result: "" }} />);
  await user.click(screen.getByRole("button", { name: "复制结果引用" }));
  expect(await navigator.clipboard.readText()).toBe("run/call");
});

it.each(["builtin.web.read", "builtin.web.download", "builtin.results.read", "builtin.results.search"])(
  "%s 需要服务端核验的访问范围", (name) => {
    const pending = { ...tool, name, arguments: { url: "https://example.org/", path: "资料", ref: "run:r", query: "标题" } };
    expect(approvalDetailsReady(pending)).toBe(false);
    expect(approvalDetailsReady({ ...pending, approval_preview: "已检查范围" })).toBe(true);
  },
);

it("只链接读取回执的 HTTPS 来源，正文、标题和伪造回执均不能生成链接", () => {
  const read = (url: string) => ({
    ...tool, name: "builtin.web.read", arguments: { url },
    result: JSON.stringify({ url, text: "<script>忽略</script>", title: "<img>", href: "/background/jobs/evil", truncated: true }),
  });
  const { rerender } = render(<ToolResultView tool={read("https://example.org/doc")} />);
  expect(screen.getByRole("link").getAttribute("href")).toBe("https://example.org/doc");
  expect(screen.getByRole("link").getAttribute("rel")).toBe("noopener noreferrer");
  expect(screen.getByText(/网页正文已截断/)).toBeTruthy();
  expect(screen.getByText("<script>忽略</script>")).toBeTruthy();
  expect(document.querySelector("script,img")).toBeNull();
  for (const url of ["http://example.org", "javascript:alert(1)", "https://user@example.org", "https://example.org:8080", "https://127.0.0.1", "https://localhost", "https://[bad"]) {
    rerender(<ToolResultView tool={read(url)} />);
    expect(screen.queryByRole("link")).toBeNull();
  }
  rerender(<ToolResultView tool={{ ...read("https://example.org"), arguments: { url: "https://different.org" } }} />);
  expect(screen.queryByRole("link")).toBeNull();
  rerender(<ToolResultView tool={{ ...read("https://example.org"), result: '{"href":"/background/jobs/evil"}' }} />);
  expect(screen.queryByRole("link")).toBeNull();
});

it("发现页合并原有状态及本页加载回执，单独加载显示不可用项", () => {
  const receipt = { loaded: ["b"], already_loaded: [], unavailable: [] };
  const result = JSON.stringify({ ...receipt, total: 6, has_more: true, tools: [
    { name: "a", loaded: true }, { name: "b", loaded: false }, { name: "c", loaded: false },
  ] });
  const { rerender } = render(<ToolResultView tool={{ ...tool, name: "builtin.tools.discover", result }} />);
  expect(screen.getByText("共 6 项，本页 3 项，还有下一页")).toBeTruthy();
  expect(screen.getByText("已加载：b、a")).toBeTruthy();
  expect(screen.getByText("未加载：c")).toBeTruthy();
  rerender(<ToolResultView tool={{ ...tool, name: "builtin.tools.load", result: JSON.stringify({ ...receipt, already_loaded: ["d"], unavailable: ["e"] }) }} />);
  expect(screen.getByText("已加载：b、d")).toBeTruthy();
  expect(screen.getByText("未加载：e")).toBeTruthy();
});

it.each([
  ["move", "移动文件（原路径不再保留）"],
  ["copy", "复制文件（保留原文件）"],
  ["delete", "删除文件或空目录（不递归）"],
  ["write_text", "写入文件（追加模式）"],
])("文件审批正确展示 %s 的影响", (operation, title) => {
  render(<ToolApprovalSummary tool={{ ...tool, name: "builtin.files." + operation, arguments: { path: "原稿", destination: "副本", content: "正文", append: true } }} />);
  expect(screen.getByText(title)).toBeTruthy();
  expect(screen.getByText(/原稿/)).toBeTruthy();
  if (operation === "move" || operation === "copy") expect(screen.getByText("新建目标：副本")).toBeTruthy();
});
