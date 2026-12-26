import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { MobileDevices } from "./MobileDevices";

const base = "/api/v1/mobile-admin";
const address = "192.168.1.11";
const json = (value: unknown) => new Response(JSON.stringify(value));
const button = (name: string) => screen.findByRole("button", { name });

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("本机选择网卡后才展示邀请，核对设备再绑定，撤销需要二次确认", async () => {
  const user = userEvent.setup();
  const device = { id: "phone-1", label: "我的手机" };
  let active = false;
  let enabled = false;
  let invited = false;
  let claimed = false;
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (url, init) => {
    if (url === base + "/access") {
      if (init?.method === "PUT") enabled = Boolean(JSON.parse(String(init.body)).enabled);
      return json({ enabled, addresses: [address], url: enabled ? "https://" + address : null });
    }
    if (url === base + "/devices") return json({
      active: active ? device : null, invitation: invited ? { id: "abc", expires_at: "2027-01-01T00:00:00Z",
        pending: claimed ? { ...device, code: "014892" } : null } : null,
    });
    if (url === base + "/invites") {
      invited = true;
      return json({ id: "abc", qr: "data:image/png;base64,AA==", payload: "临时配对数据" });
    }
    if (url === base + "/invites/abc/confirm") { active = true; invited = false; return json({ confirmed: true }); }
    if (url === base + "/devices/phone-1" && init?.method === "DELETE") { active = false; return json({ revoked: true }); }
    throw new Error("未预期的接口");
  });
  vi.stubGlobal("fetch", fetch);
  render(<MobileDevices />);
  expect(await screen.findByDisplayValue(address)).toBeTruthy();
  expect(screen.queryByText("生成配对二维码")).toBeNull();
  await user.click(await button("开启访问"));
  expect(fetch).toHaveBeenCalledWith(base + "/access", expect.objectContaining({
    method: "PUT", body: JSON.stringify({ enabled: true, lan_address: address }),
  }));
  await user.click(await button("生成配对二维码"));
  expect(await screen.findByAltText("手机配对二维码")).toBeTruthy();
  claimed = true;
  await user.click(await button("刷新状态"));
  expect(await screen.findByText("014892")).toBeTruthy();
  expect(screen.queryByAltText("手机配对二维码")).toBeNull();
  expect(active).toBe(false);
  await user.click(await button("核对一致，允许绑定"));
  expect(fetch).toHaveBeenCalledWith(base + "/invites/abc/confirm", expect.objectContaining({
    body: JSON.stringify({ device_id: "phone-1" }), method: "POST",
  }));
  await user.click(await button("撤销绑定"));
  expect(active).toBe(true);
  await user.click(await button("确认撤销"));
  await waitFor(() => expect(active).toBe(false));
  await user.click(await button("停用访问"));
  expect(await button("开启访问")).toBeTruthy();
});

it.each([
  { action: "开启", failed: "devices" },
  { action: "开启", failed: "access" },
  { action: "停用", failed: "devices" },
  { action: "停用", failed: "access" },
])("$action 成功后 $failed 回读失败不沿用旧开关，刷新只重读", async ({ action, failed }) => {
  const user = userEvent.setup();
  const enable = action === "开启";
  let enabled = !enable;
  let outage = true;
  let writes = 0;
  vi.stubGlobal("fetch", vi.fn<typeof globalThis.fetch>(async (url, init) => {
    if (init?.method === "PUT") {
      writes++;
      enabled = JSON.parse(String(init.body)).enabled;
    } else if (writes && outage && url === base + "/" + failed) {
      return new Response(null, { status: 503 });
    }
    if (url === base + "/access") return json({ enabled, addresses: [address], url: enabled ? "https://" + address : null });
    if (url === base + "/devices") return json({ active: { id: "phone-1", label: "我的手机" }, invitation: null });
    throw new Error("未预期的接口");
  }));
  render(<MobileDevices />);
  await screen.findByText("我的手机");
  await user.click(await button(action + "访问"));
  expect((await screen.findByRole("alert")).textContent).toContain("503");
  expect(enabled).toBe(enable);
  expect(screen.queryByText(enable ? "已关闭" : "已开启")).toBeNull();
  expect(screen.queryByText(action + "访问")).toBeNull();
  expect(screen.queryByText("撤销绑定")).toBeNull();
  if (failed === "devices") {
    expect(screen.getByText(enable ? "已开启" : "已关闭")).toBeTruthy();
    expect(screen.getByText(enable ? "停用访问" : "开启访问").hasAttribute("disabled")).toBe(!enable);
  } else {
    expect(screen.getByText("状态未知")).toBeTruthy();
    expect(screen.queryByText(enable ? "停用访问" : "开启访问")).toBeNull();
  }

  outage = false;
  await user.click(await button("刷新状态"));
  expect(await screen.findByText("我的手机")).toBeTruthy();
  expect(screen.getByText(enable ? "已开启" : "已关闭")).toBeTruthy();
  expect(screen.getByText(enable ? "停用访问" : "开启访问").hasAttribute("disabled")).toBe(false);
  expect(screen.queryByRole("alert")).toBeNull();
  expect(writes).toBe(1);
});

it("刷新丢弃迟到的开启状态，读到保留的绑定前不能重新开启", async () => {
  const user = userEvent.setup();
  let finishAccess!: (response: Response) => void;
  let finishDevices!: (response: Response) => void;
  const oldAccess = new Promise<Response>((resolve) => { finishAccess = resolve; });
  const devices = new Promise<Response>((resolve) => { finishDevices = resolve; });
  let reads = 0;
  vi.stubGlobal("fetch", vi.fn<typeof globalThis.fetch>(async (url) => {
    if (url === base + "/access") return ++reads === 1 ? oldAccess : json({ enabled: false, addresses: [address] });
    if (url === base + "/devices") return devices;
    throw new Error("未预期的接口");
  }));
  render(<MobileDevices />);
  await user.click(await button("刷新状态"));
  expect((await button("开启访问")).hasAttribute("disabled")).toBe(true);
  await act(async () => { finishAccess(json({ enabled: true, url: "https://" + address, addresses: [address] })); });
  expect(screen.getByText("已关闭")).toBeTruthy();
  await act(async () => { finishDevices(json({ active: { id: "phone-1", label: "原手机" }, invitation: null })); });
  expect(screen.getByText("原手机")).toBeTruthy();
  expect(screen.getByText("开启访问").hasAttribute("disabled")).toBe(false);
});

it("设备列表读取中仍可停用，迟到的旧列表不会覆盖新状态", async () => {
  const user = userEvent.setup();
  let enabled = true;
  let finish!: (response: Response) => void;
  const oldList = new Promise<Response>((resolve) => { finish = resolve; });
  vi.stubGlobal("fetch", vi.fn<typeof globalThis.fetch>(async (url, init) => {
    if (url === base + "/access") {
      if (init?.method === "PUT") enabled = JSON.parse(String(init.body)).enabled;
      return json({ enabled, addresses: [address], url: enabled ? "https://" + address : null });
    }
    if (url === base + "/devices") return enabled ? oldList
      : json({ active: { id: "phone-2", label: "新手机" }, invitation: null });
    throw new Error("未预期的接口");
  }));
  render(<MobileDevices />);
  await user.click(await button("停用访问"));
  expect(await screen.findByText("新手机")).toBeTruthy();
  await act(async () => { finish(json({ active: { id: "phone-1", label: "旧手机" }, invitation: null })); });
  expect(screen.getByText("已关闭")).toBeTruthy();
  expect(screen.queryByText("旧手机")).toBeNull();
  expect(screen.getByText("新手机")).toBeTruthy();
});

it("邀请轮询发现另一页已停用时，不能凭旧邀请重新开启访问", async () => {
  vi.useFakeTimers();
  let enabled = true;
  let finish!: (response: Response) => void;
  const updated = new Promise<Response>((resolve) => { finish = resolve; });
  vi.stubGlobal("fetch", vi.fn<typeof globalThis.fetch>(async (url) => {
    if (url === base + "/access") return json({ enabled, addresses: [address], url: enabled ? "https://" + address : null });
    if (url === base + "/devices") return enabled
      ? json({ active: null, invitation: { id: "abc", expires_at: "2027-01-01T00:00:00Z", pending: null } })
      : updated;
    throw new Error("未预期的接口");
  }));
  render(<MobileDevices />);
  await act(async () => { await vi.advanceTimersByTimeAsync(0); });
  expect(screen.getByText("取消邀请")).toBeTruthy();
  enabled = false;
  await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
  expect(screen.getByText("已关闭")).toBeTruthy();
  expect(screen.getByText("开启访问").hasAttribute("disabled")).toBe(true);
  await act(async () => { finish(json({ active: { id: "phone-1", label: "刚绑定的手机" }, invitation: null })); });
  expect(screen.getByText("刚绑定的手机")).toBeTruthy();
  expect(screen.getByText("开启访问").hasAttribute("disabled")).toBe(false);
});

it("读取设备权限失败时不给出操作入口", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({
    error: { code: "local_only", message: "请在电脑本机设置页操作" },
  }), { status: 403 })));
  render(<MobileDevices />);
  expect((await screen.findByRole("alert")).textContent).toContain("本机");
  expect(screen.getByText("状态未知")).toBeTruthy();
  expect(screen.queryByText("开启访问")).toBeNull();
});
