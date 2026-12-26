import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { GoogleConfirmation } from "./GoogleConfirmation";

const endpoint = "/api/v1/connectors/google/confirmation";
const pending = {
  id: "request-1", service: "Gmail", tool: "send_message", title: "确认发送",
  message: '收件人 example@example.invalid\n![图片](https://example.invalid/a) <img src="https://example.invalid/b">',
  choices: [
    { value: "ALLOW_ONCE", label: "允许一次" },
    { value: "DENY_ONCE", label: "拒绝本次" },
    { value: "ALLOW_AUDIENCE_ALWAYS", label: "始终允许这些收件人" },
  ],
};
const json = (value: unknown) => new Response(JSON.stringify(value));
const button = (name: string | RegExp) => screen.getByRole("button", { name });

async function mount() {
  vi.useFakeTimers();
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(json({ pending }));
  vi.stubGlobal("fetch", fetch);
  const view = render(<GoogleConfirmation />);
  await act(async () => { await vi.advanceTimersByTimeAsync(0); });
  return { fetch, view };
}

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("原样展示目标与内容，不加载资源，默认聚焦拒绝", async () => {
  const { fetch, view } = await mount();
  expect(document.activeElement).toBe(button("拒绝本次"));
  const dialog = screen.getByRole("dialog");
  expect(dialog.textContent).toContain("Gmail · send_message");
  expect(dialog.textContent).toContain(pending.title);
  expect(dialog.textContent).toContain(pending.message);
  expect(dialog.querySelector("img, a, iframe")).toBeNull();
  fetch.mockResolvedValueOnce(json({ ok: true })).mockResolvedValueOnce(json({ pending: null }));
  await act(async () => { fireEvent.click(button("拒绝本次")); });
  expect(fetch).toHaveBeenNthCalledWith(2, endpoint, expect.objectContaining({
    method: "POST", body: JSON.stringify({ id: pending.id, choice: "DENY_ONCE" }),
  }));
  expect(view.queryByRole("dialog")).toBeNull();
});

it("持久授权单独确认，重复点击和等待期间不重放，卸载中止提交", async () => {
  const { fetch, view } = await mount();
  fireEvent.click(button(/持久授权 · 始终允许这些收件人/));
  expect(document.activeElement).toBe(button("取消"));
  expect(screen.getByRole("alert").textContent).toContain("保存规则");
  expect(fetch).toHaveBeenCalledTimes(1);
  fetch.mockImplementationOnce(() => new Promise<Response>(() => {}));
  fireEvent.click(button("确认持久授权"));
  fireEvent.click(button("确认持久授权"));
  await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(fetch).toHaveBeenLastCalledWith(endpoint, expect.objectContaining({
    method: "POST", body: JSON.stringify({ id: pending.id, choice: "ALLOW_AUDIENCE_ALWAYS" }),
  }));
  view.unmount();
  expect(fetch.mock.calls[1][1]?.signal?.aborted).toBe(true);
});

it("轮询更新或过期立即丢弃二次确认，关闭仅提交取消", async () => {
  const { fetch } = await mount();
  fireEvent.click(button(/持久授权 ·/));
  fetch.mockResolvedValueOnce(json({ pending: null }))
    .mockResolvedValueOnce(json({ pending: { ...pending, id: "request-2" } }));
  await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
  expect(screen.queryByRole("dialog")).toBeNull();
  await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
  expect(screen.queryByText("确认持久授权")).toBeNull();
  fetch.mockResolvedValueOnce(json({ ok: true })).mockResolvedValueOnce(json({ pending: null }));
  await act(async () => { fireEvent.click(button("关闭Google 操作确认")); });
  expect(fetch).toHaveBeenNthCalledWith(4, endpoint, expect.objectContaining({
    method: "POST", body: JSON.stringify({ id: "request-2", choice: "cancel" }),
  }));
});

it("断网撤下旧选择，读取不重叠，卸载清理在途轮询", async () => {
  const { fetch, view } = await mount();
  fetch.mockRejectedValueOnce(new TypeError("private-error"))
    .mockImplementationOnce(() => new Promise<Response>(() => {}));
  await act(async () => { await vi.advanceTimersByTimeAsync(12000); });
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.getByRole("alert").textContent).not.toContain("private-error");
  expect(fetch).toHaveBeenCalledTimes(3);
  view.unmount();
  expect(fetch.mock.calls[2][1]?.signal?.aborted).toBe(true);
});

it("提交过期只显示结果未知，不重放用户选择", async () => {
  const { fetch } = await mount();
  fetch.mockResolvedValueOnce(new Response("expired", { status: 409 }));
  await act(async () => { fireEvent.click(button("允许一次")); });
  expect(screen.getByRole("alert").textContent).toContain("不会自动重新提交");
  await act(async () => { await vi.advanceTimersByTimeAsync(8000); });
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(fetch.mock.calls[1][1]?.body).toBe(JSON.stringify({ id: pending.id, choice: "ALLOW_ONCE" }));
});
