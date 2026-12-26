import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { ConnectorsPanel } from "./ConnectorsPanel";

const base = "/api/v1/connectors";
const available = {
  id: "sample", name: "示例订阅", category: "资讯", description: "获取动态", kind: "npm",
  help_url: "", state: "available", detail: "", can_write: true, can_watch: true,
  fields: [{ key: "token", label: "访问令牌", secret: true, required: true, hint: "" }],
  write_enabled: false, watch_enabled: false, tools: [] as string[], source: null,
};
const connected = { ...available, state: "connected", tools: ["list_items"] };
const json = (data: unknown, status = 200) => new Response(JSON.stringify(data), { status });
const button = (name: string | RegExp) => screen.getByRole("button", { name });
const nextButton = (name: string | RegExp) => screen.findByRole("button", { name });

function mount(...items: (typeof available & { disabled_tools?: string[] })[]) {
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(json({ items }));
  vi.stubGlobal("fetch", fetch);
  render(<ConnectorsPanel />);
  return fetch;
}

afterEach(() => { vi.unstubAllGlobals(); });

it("按类别和工具名组合筛选，键盘展开服务", async () => {
  const user = userEvent.setup();
  mount(connected, { ...available, id: "other", name: "示例日程", category: "办公" });
  await user.selectOptions(await screen.findByRole("combobox"), "资讯");
  expect(screen.queryByText("示例日程")).toBeNull();
  await user.type(screen.getByRole("searchbox"), "LIST_ITEMS");
  await user.tab();
  await user.tab();
  await user.keyboard("{Enter}");
  expect(button("重新授权")).toBeTruthy();
  await user.type(screen.getByRole("searchbox"), "x");
  expect(screen.getByText("没有匹配的连接器")).toBeTruthy();
});

it("默认只读，重新授权显式选择写入，敏感字段不回填", async () => {
  const fetch = mount(available);
  fireEvent.click(await nextButton(/示例订阅/));
  const secret = screen.getByLabelText("访问令牌") as HTMLInputElement;
  expect(secret.type).toBe("password");
  expect(secret.required).toBe(true);
  fireEvent.change(secret, { target: { value: "fixture-only" } });
  fetch.mockResolvedValueOnce(json(connected));
  fireEvent.click(button("安装并授权"));
  expect(secret.value).toBe("");
  expect(fetch).toHaveBeenLastCalledWith(`${base}/sample/install`, expect.objectContaining({
    method: "POST", body: JSON.stringify({ values: { token: "fixture-only" }, write_enabled: false }),
  }));
  fireEvent.click(await nextButton("重新授权"));
  expect((screen.getByLabelText("访问令牌") as HTMLInputElement).value).toBe("");
  fireEvent.change(screen.getByLabelText("访问令牌"), { target: { value: "replacement" } });
  fireEvent.click(screen.getByRole("checkbox"));
  fetch.mockResolvedValueOnce(json({ ...connected, write_enabled: true }));
  fireEvent.click(button("确认重新授权"));
  expect(await screen.findByText(/已授权写入，仍需审批/)).toBeTruthy();
  expect(JSON.parse(String(fetch.mock.calls[2][1]?.body))).toEqual({
    values: { token: "replacement" }, write_enabled: true,
  });
});

it("试读后单独确认，过期重新试读，停止采集仍保留连接", async () => {
  const fetch = mount(connected);
  fireEvent.click(await nextButton(/示例订阅/));
  const preview = { ...connected, preview_ref: "ref1", count: 3, more: true };
  fetch.mockResolvedValueOnce(json(preview));
  fireEvent.click(button("试读"));
  expect(await screen.findByText(/至少 3 条/)).toBeTruthy();
  expect(fetch).toHaveBeenCalledTimes(2);
  fetch.mockResolvedValueOnce(json({ error: { message: "试读已过期", code: "expired" } }, 409));
  fireEvent.click(button("确认持续读取"));
  expect((await screen.findByRole("alert")).textContent).toBe("试读已过期");
  expect(screen.queryByRole("button", { name: "确认持续读取" })).toBeNull();
  fetch.mockResolvedValueOnce(json({ ...preview, preview_ref: "ref2" }));
  fireEvent.click(button("试读"));
  fetch.mockResolvedValueOnce(json({ ...connected, watch_enabled: true,
    source: { status: "active", interval: 600, last_success: null, last_error: "读取失败" } }));
  fireEvent.click(await nextButton("确认持续读取"));
  expect(await screen.findByText("读取失败")).toBeTruthy();
  expect(fetch).toHaveBeenLastCalledWith(`${base}/sample/watch`, expect.objectContaining({
    method: "POST", body: JSON.stringify({ preview_ref: "ref2" }),
  }));
  fetch.mockResolvedValueOnce(json(connected));
  fireEvent.click(button("停止持续读取"));
  expect(await nextButton("试读")).toBeTruthy();
  expect(fetch.mock.calls.at(-1)?.[0]).toBe(`${base}/sample/unwatch`);
});

it("更新、停止、重连和确认卸载逐项提交", async () => {
  const fetch = mount(connected);
  fireEvent.click(await nextButton(/示例订阅/));
  fetch.mockResolvedValueOnce(json({ ...connected, detail: "更新完成" }));
  fireEvent.click(button("更新"));
  await screen.findByText("更新完成");
  fetch.mockResolvedValueOnce(json({ ...available, state: "disconnected" }));
  fireEvent.click(button("停止连接"));
  fetch.mockResolvedValueOnce(json(connected));
  fireEvent.click(await nextButton("重新连接"));
  await nextButton("停止连接");
  fireEvent.click(button("卸载"));
  expect(fetch).toHaveBeenCalledTimes(4);
  fetch.mockResolvedValueOnce(json(available));
  fireEvent.click(button("确认卸载"));
  expect(await nextButton("安装并授权")).toBeTruthy();
  expect(fetch.mock.calls.map(([url]) => url)).toEqual([base, ...["update", "disconnect", "reconnect", "uninstall"]
    .map((action) => `${base}/sample/${action}`)]);
});

it("读取失败可重试，写入异常只报告结果未知，不显示异常原文或自动重放", async () => {
  const fetch = vi.fn<typeof globalThis.fetch>().mockRejectedValueOnce(new TypeError("offline"))
    .mockResolvedValueOnce(json({ items: [available] })).mockRejectedValueOnce(new TypeError("private-value"));
  vi.stubGlobal("fetch", fetch);
  render(<ConnectorsPanel />);
  fireEvent.click(await nextButton("重新读取"));
  fireEvent.click(await nextButton(/示例订阅/));
  fireEvent.change(screen.getByLabelText("访问令牌"), { target: { value: "private-value" } });
  fireEvent.click(button("安装并授权"));
  expect((await screen.findByRole("alert")).textContent).toContain("无法确认操作结果");
  expect(document.body.textContent).not.toContain("private-value");
  expect((screen.getByLabelText("访问令牌") as HTMLInputElement).value).toBe("");
  expect(fetch).toHaveBeenCalledTimes(3);
});

it("区分系统存储方式和包运行条件，按禁用工具名定位权限说明", async () => {
  mount({ ...connected, disabled_tools: ["blocked_write"] },
    { ...available, id: "other", name: "其他服务", kind: "uv" });
  expect(screen.getByText(/Windows 使用 DPAPI.*其他系统.*私有文件/)).toBeTruthy();
  fireEvent.click(await nextButton(/其他服务/));
  expect(screen.getByText(/本机已安装 uv/)).toBeTruthy();
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "blocked_write" } });
  expect(screen.queryByText("其他服务")).toBeNull();
  fireEvent.click(button(/示例订阅/));
  expect(screen.getByText(/Node.js 和 npm/)).toBeTruthy();
  expect(screen.getByText("blocked_write")).toBeTruthy();
  expect(screen.getByText(/工具已禁用.*重新选择权限/)).toBeTruthy();
});
