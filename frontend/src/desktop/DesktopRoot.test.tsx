import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import { DesktopRoot, type DesktopControls } from "./DesktopRoot";

const native = vi.hoisted(() => ({
  invoke: vi.fn(), listen: vi.fn(), bind: vi.fn(), getNotification: vi.fn(), dispose: vi.fn(),
}));
vi.mock("@tauri-apps/api/core", () => ({ invoke: native.invoke }));
vi.mock("@tauri-apps/api/event", () => ({ listen: native.listen }));
vi.mock("../api", () => ({ getNotification: native.getNotification, getTaskFollowup: async () => ({ followup: null }) }));
vi.mock("./transport", () => ({ bindDesktop: native.bind, desktopConnected: () => native.bind.mock.calls.length > 0 }));
vi.mock("../App", async () => {
  const { useState } = await import("react");
  const { SettingsPanel } = await import("../SettingsPanel");
  const { FollowupDetails } = await import("../FollowupDetails");
  return {
    App: ({ desktop }: { desktop: DesktopControls }) => {
      const [editing, setEditing] = useState(false);
      return desktop.layout({
        active: "assistant", theme: "dark", selectedId: null, sessions: [], activeIds: [], pinned: [],
        unread: 0, syncError: "", sessionError: "", onRetrySessions: vi.fn(), loading: false, onNew: vi.fn(), onOpen: vi.fn(),
        onMenu: vi.fn(), onNavigate: vi.fn(), onSettings: () => setEditing(true), onSelectHit: vi.fn(),
        children: <>
          <div>当前定位 {desktop.action?.item?.title || desktop.action?.kind}</div>
          <FollowupDetails taskId="first" desktopTask={{ title: "试播录屏", deadline: null,
            planning: { kind: "task", event_time: null, scheduled_time: null, time_text: "", related_task_id: null } }} taskVersion={1} taskStatus="pending" timezone="Asia/Shanghai" schedulerEnabled onChanged={vi.fn()} />
          {editing && <SettingsPanel settings={null} desktop={desktop} loading={false} busyKey={null} onClose={() => setEditing(false)}
            onToggleTool={vi.fn()} onToggleSkill={vi.fn()} onReconnectMcp={vi.fn()} />}
        </>,
      });
    },
  };
});

const saved = { mode: "local", endpoint: "https://model.example/v1", model: "alpha", vision: false, transcription: "", embedding: "", notifications: false, workspace: "" };
const ready = { state: "ready", settings: saved, port: 3456, token: "temporary", hasSecret: true, scope: "local", workspace: "D:\\工作区" };
let action: string | null;
let wake: () => void;

beforeEach(() => {
  vi.resetAllMocks();
  action = null;
  native.listen.mockImplementation(async (_name, callback) => { wake = callback; return native.dispose; });
  native.invoke.mockImplementation(async (key) => {
    if (key === "connect") return ready;
    if (key === "take_action") return action;
    if (key === "service_alive") return true;
    if (key === "show_window") return;
    return false;
  });
});

it("首次设置失败有诊断，保持表单但不回显或复用密钥", async () => {
  const user = userEvent.setup();
  native.invoke.mockResolvedValueOnce({ state: "setup", settings: null, workspace: "", message: "", hasSecret: false });
  render(<DesktopRoot />);
  await user.type(await screen.findByLabelText("模型接口地址"), "https://model.example/v1");
  await user.type(screen.getByLabelText("聊天模型"), "alpha");
  await user.type(screen.getByLabelText("模型密钥"), "temporary-key");
  native.invoke.mockResolvedValueOnce({ state: "error", settings: null, workspace: "", message: "服务拒绝访问" });
  await user.click(screen.getByRole("button", { name: "启动本机工作区" }));
  expect((await screen.findByRole("alert")).textContent).toContain("服务拒绝访问");
  expect(native.invoke).toHaveBeenCalledWith("connect", { connection: { ...saved, secret: "temporary-key", reuseSecret: false } });
  expect((screen.getByLabelText("聊天模型") as HTMLInputElement).value).toBe("alpha");
  expect((screen.getByLabelText("模型密钥") as HTMLInputElement).value).toBe("");
  expect(native.bind).not.toHaveBeenCalled();
});

it("本机识图和转写须显式开启，重连只传入当前配置", async () => {
  const user = userEvent.setup();
  render(<DesktopRoot />);
  await user.click(await screen.findByRole("button", { name: "连接与桌面设置" }));
  await user.click(screen.getByText("工作目录、识图、转写与向量模型"));
  const vision = screen.getByLabelText("聊天模型支持识图") as HTMLInputElement;
  const speech = screen.getByLabelText("转写模型（可选）") as HTMLInputElement;
  expect(vision.checked).toBe(false);
  expect(speech.value).toBe("");
  await user.click(vision);
  await user.type(speech, " speech ");
  native.invoke.mockResolvedValueOnce({ ...ready, state: "error", message: "重试连接" });
  await user.click(screen.getByRole("button", { name: "应用并重新连接" }));
  expect(native.invoke).toHaveBeenCalledWith("connect", { connection: {
    ...saved, vision: true, transcription: "speech", workspace: ready.workspace, reuseSecret: true, secret: "",
  } });
});

it("切换服务类型不带出原凭据和工作路径，取消时保持现有连接", async () => {
  const user = userEvent.setup();
  render(<DesktopRoot />);
  await user.click(await screen.findByRole("button", { name: "连接与桌面设置" }));
  expect(screen.getByText("模型密钥已保存")).toBeTruthy();
  expect(screen.getByRole("button", { name: "连接器" })).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "连接已有服务" }));
  expect((screen.getByLabelText("dotClaw 服务地址") as HTMLInputElement).value).toBe("");
  expect((screen.getByLabelText("访问令牌") as HTMLInputElement).value).toBe("");
  expect(screen.queryByText("D:\\工作区")).toBeNull();
  await user.type(screen.getByLabelText("dotClaw 服务地址"), "https://work.example");
  action = "assistant";
  act(() => wake());
  await screen.findByText(/结束当前操作后将打开个人助理/);
  expect(screen.queryByText("当前定位 assistant")).toBeNull();
  expect((screen.getByLabelText("dotClaw 服务地址") as HTMLInputElement).value).toBe("https://work.example");
  await user.click(screen.getByRole("button", { name: "关闭设置" }));
  await screen.findByText("当前定位 assistant");
  expect(native.invoke.mock.calls.filter(([key]) => key === "connect")).toHaveLength(1);
  expect(native.bind).toHaveBeenCalledTimes(1);
});

it.each(["reminder", "recovery_summary"])("另一条 %s 提醒不得打断跟进编辑，取消跳转后不自动定位", async (kind) => {
  const user = userEvent.setup();
  render(<DesktopRoot />);
  await user.click(await screen.findByRole("button", { name: "设置跟进" }));
  const text = await screen.findByRole("textbox", { name: "跟进约定" }) as HTMLTextAreaElement;
  await user.type(text, "明天下午核对材料");
  action = "notification:82";
  native.getNotification.mockResolvedValueOnce({ kind, title: "另一条提醒", members: [{ task_id: "other" }] });
  act(() => wake());
  await user.click(await screen.findByRole("button", { name: "取消跳转" }));
  expect(text.value).toBe("明天下午核对材料");
  await user.click(screen.getByRole("button", { name: "关闭跟进设置" }));
  expect(screen.queryByText("当前定位 另一条提醒")).toBeNull();
});

it("冷启动和再次唤起重新查询通知，过期时只打开通知列表", async () => {
  action = "notification:81";
  native.getNotification.mockResolvedValueOnce({ kind: "followup", title: "材料将截止" });
  const { unmount } = render(<DesktopRoot />);
  await screen.findByText("当前定位 材料将截止");
  expect(native.getNotification).toHaveBeenCalledWith(81);
  action = "notification:91";
  native.getNotification.mockResolvedValueOnce({ kind: "reminder", members: [], superseded_at: "old" });
  act(() => wake());
  expect((await screen.findByRole("status")).textContent).toContain("通知已失效");
  expect(screen.getByText("当前定位 notifications")).toBeTruthy();
  action = "assistant";
  act(() => wake());
  await screen.findByText("当前定位 assistant");
  unmount();
  await waitFor(() => expect(native.dispose).toHaveBeenCalledOnce());
});

it("上次外部服务离线时，失败页改连其他工作区也先提示草稿分区变化", async () => {
  native.invoke.mockResolvedValueOnce({
    ...ready, state: "error", message: "无法连接指定服务", scope: "",
    settings: { ...saved, mode: "external", endpoint: "https://cloud.example" },
  });
  render(<DesktopRoot />);
  await screen.findByText("无法连接指定服务");
  expect(screen.queryByText(/无法恢复这里的草稿和置顶/)).toBeNull();
  await userEvent.setup().click(screen.getByRole("button", { name: "在本机运行" }));
  expect(screen.getByText(/无法恢复这里的草稿和置顶/)).toBeTruthy();
});

it("外部服务永远收不到本地通知 ID", async () => {
  action = "notification:999";
  native.invoke.mockResolvedValueOnce({ ...ready, scope: "remote", settings: { ...saved, mode: "external", endpoint: "https://cloud.example" } });
  render(<DesktopRoot />);
  expect(await screen.findByText(/请先切回本机/)).toBeTruthy();
  expect(native.getNotification).not.toHaveBeenCalled();
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "连接与桌面设置" }));
  expect(screen.queryByText(/无法恢复这里的草稿和置顶/)).toBeNull();
  expect(screen.queryByRole("button", { name: "连接器" })).toBeNull();
  await user.click(screen.getByRole("button", { name: "在本机运行" }));
  expect(screen.getByText(/无法恢复这里的草稿和置顶/)).toBeTruthy();
});
