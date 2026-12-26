import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { MobileDevices } from "./MobileDevices";

const base = "/api/v1/mobile-admin";
const address = "192.168.1.11";
const json = (value: unknown) => new Response(JSON.stringify(value));
const button = (name: string) => screen.findByRole("button", { name });

afterEach(() => vi.unstubAllGlobals());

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

it("读取设备权限失败时不给出操作入口", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({
    error: { code: "local_only", message: "请在电脑本机设置页操作" },
  }), { status: 403 })));
  render(<MobileDevices />);
  expect((await screen.findByRole("alert")).textContent).toContain("本机");
  expect(screen.queryByText("开启访问")).toBeNull();
});
