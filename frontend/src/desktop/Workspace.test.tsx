import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, expect, it, vi } from "vitest";
import { App } from "../App";
import { PersonalTasks } from "../PersonalTasks";
import { DesktopLayout } from "./DesktopLayout";
import type { DesktopControls } from "./DesktopRoot";
import { bindDesktop } from "./transport";

const desktop: DesktopControls = {
  mode: "local", connection: <div>本机连接表单</div>, options: <div>系统行为设置</div>,
  layout: (props) => <DesktopLayout {...props} local host="" notice="" clearNotice={vi.fn()} />,
};
const time = "2026-09-01T09:00:00Z";
const session = { id: "s1", title: "准备材料", agent_id: "default", model: "desktop-chat", created_at: time, updated_at: time };
const note = { id: 81, kind: "background", title: "后台已结束", read_at: time, created_at: time, body: "查看演示材料", members: [], deliveries: [], background_job_id: "job1" };
const result = (body: unknown, status = 200) => Response.json(body, { status });

beforeAll(() => bindDesktop({ port: 31233, token: "isolated", scope: "local", settings: { model: "sample-model" } }));
afterEach(() => { vi.unstubAllGlobals(); sessionStorage.clear(); localStorage.clear(); });

function fixture(handleRequest?: (path: string, init: RequestInit) => Response | Promise<Response> | undefined) {
  const access = { allowed: true };
  const fetcher = vi.fn(async (url: string, init: RequestInit) => {
    const { pathname, searchParams } = new URL(url);
    const path = pathname.replace("/api/v1", "");
    const override = handleRequest?.(path, init);
    if (override) return override;
    if (path === "/options") return result({ models: ["desktop-chat"], agents: [], default_agent_id: "default", default_model: "desktop-chat" });
    if (path === "/sessions") return result([session, { ...session, id: "archived", title: "历史对话", archived: true }]);
    if (path === "/sessions/s1") return result({ ...session, messages: [
      { id: "a", role: "assistant", created_at: time, content: "已完成 [打开任务](/?workspace=background&job=job1) ![流程图](https://assets.example/diagram.png)" },
    ] });
    if (path.endsWith("/activity")) return result(null);
    if (path === "/assistant/state") return result({ current_episode: null, active_turn: null, focus: null, model_id: "desktop-chat",
      organizing: { pending: 0, failed: 0, running_batch_id: null, index_failed_turn_ids: [], index_failed_count: 0, blocked_batch_id: null, failed_batch_ids: [] } });
    if (path === "/notifications/capabilities") return result({ system_channel: "windows", native_enabled: true });
    if (path === "/notifications/81") return access.allowed ? result(note) : result({ message: "无权查看" }, 403);
    if (path === "/notifications") return result({
      items: access.allowed && !searchParams.has("limit") ? [note] : [], unread_count: 0, watermark: 81, next_before_id: null,
    });
    if (path.startsWith("/background/")) return result({ message: "工作记录已删除" }, 404);
    if (init.method === "POST") throw new Error("导航不允许提交写入");
    return result({ items: [], next_cursor: null, next_before_id: null, unread_count: 0, watermark: 81 });
  });
  vi.stubGlobal("fetch", fetcher);
  return { access, fetcher };
}

const button = (name: string) => screen.getByRole("button", { name });
const key = (key: string) => fireEvent.keyDown(window, { ctrlKey: true, key });

it("首次列表到达前主动新建对话，不能改选历史会话", async () => {
  let finish!: (response: Response) => void;
  fixture((path) => path === "/sessions" ? new Promise((resolve) => { finish = resolve; }) : undefined);
  render(<App desktop={desktop} />);
  key("n");
  finish(result([session]));
  await screen.findByRole("button", { name: "准备材料" });
  expect(screen.queryByRole("button", { name: "当前会话更多操作" })).toBeNull();
});

it("首次列表失败保留置顶，主动重试得到空列表后才清理", async () => {
  const pins = "desktop.local.dotclaw.pins.v1";
  localStorage.setItem(pins, JSON.stringify(["s1"]));
  let offline = true;
  fixture((path) => path === "/sessions" ? offline ? result({}, 503) : result([]) : undefined);
  render(<App desktop={desktop} />);
  const retry = await screen.findByRole("button", { name: "重试读取会话" });
  expect(localStorage.getItem(pins)).toBe('["s1"]');
  offline = false;
  fireEvent.click(retry);
  await waitFor(() => expect(localStorage.getItem(pins)).toBe("[]"));
});

it.each([true, false])("创建对话期间继续输入，迟到的回执不改选、不清后续输入，切换会话 %s", async (switchChat) => {
  const created = { ...session, id: "s2", title: "新对话" };
  let finish!: (response: Response) => void;
  const sent: string[] = [];
  fixture((path, init) => {
    if (path === "/sessions" && init.method === "POST") return new Promise((resolve) => { finish = resolve; });
    if (path === "/sessions/s2") return result({ ...created, messages: [] });
    if (path === "/sessions/s2/messages") {
      sent.push(JSON.parse(String(init.body)).content);
      return new Response('event: run.cancelled\ndata: {"run_id":"r2"}\n\n', { headers: { "Content-Type": "text/event-stream" } });
    }
  });
  render(<App desktop={desktop} />);
  await screen.findByRole("button", { name: "准备材料" });
  key("n");
  const input = () => screen.getByRole("textbox", { name: "输入消息" }) as HTMLTextAreaElement;
  fireEvent.change(input(), { target: { value: "第一条" } });
  fireEvent.click(button("发送消息"));
  await waitFor(() => expect(finish).toBeDefined());
  if (switchChat) fireEvent.click(button("准备材料"));
  fireEvent.change(input(), { target: { value: "后续输入" } });
  finish(result(created, 201));
  await waitFor(() => expect(sent).toEqual(["第一条"]));
  expect(input().value).toBe("后续输入");
  expect(button("准备材料").getAttribute("aria-current")).toBe(switchChat ? "page" : null);
});

it("窄窗可从抽屉找到会话、归档和设置，唤起助理收起详情并聚焦", async () => {
  vi.stubGlobal("innerWidth", 520);
  fixture();
  const { rerender } = render(<App desktop={desktop} />);
  await screen.findByText("今天想安排什么？");
  fireEvent.click(button("打开会话列表"));
  const nav = within(await screen.findByRole("dialog", { name: "会话导航" }));
  fireEvent.click(nav.getByRole("button", { name: "已归档" }));
  expect(await nav.findByRole("button", { name: "历史对话" })).toBeTruthy();
  fireEvent.click(nav.getByRole("button", { name: "返回最近会话" }));
  fireEvent.click(nav.getByRole("button", { name: "准备材料" }));
  await screen.findByRole("link", { name: "打开任务" });
  key("k");
  const query = await screen.findByRole("searchbox");
  fireEvent.change(query, { target: { value: "个人助理" } });
  fireEvent.keyDown(query, { key: "Enter" });
  fireEvent.click(button("进展"));
  expect(screen.getByRole("complementary", { name: "事务跟进" })).toBeTruthy();
  rerender(<App desktop={{ ...desktop, action: { kind: "assistant" } }} />);
  await waitFor(() => expect(document.activeElement?.id).toBe("assistant-message-input"));
  expect(screen.queryByRole("complementary", { name: "事务跟进" })).toBeNull();
  key(",");
  expect(await screen.findByText("本机连接表单")).toBeTruthy();
  key("n");
  expect(screen.getByRole("dialog", { name: "设置" })).toBeTruthy();
});

it("链接留在同一窗口、外部图片只给链接，引用追加原草稿，关闭标签不删除会话", async () => {
  const { fetcher } = fixture();
  render(<App desktop={desktop} />);
  fireEvent.click(await screen.findByRole("button", { name: "准备材料" }));
  const link = await screen.findByRole("link", { name: "打开任务" });
  expect(screen.getByRole("link", { name: /在浏览器打开图片（assets.example）/ })).toBeTruthy();
  expect(screen.queryByRole("img", { name: "流程图" })).toBeNull();
  fireEvent.change(screen.getByRole("textbox", { name: "输入消息" }), { target: { value: "继续研究" } });
  fireEvent.click(button("引用到输入框"));
  expect(fireEvent.click(link)).toBe(false);
  await screen.findByRole("button", { name: "重试" });
  fireEvent.click(button("返回对话"));
  const input = await screen.findByRole("textbox", { name: "输入消息" }) as HTMLTextAreaElement;
  expect(input.value.startsWith("继续研究\n\n已完成")).toBe(true);
  expect(location.search).toBe("");
  key("w");
  expect(screen.queryByRole("button", { name: "切换标签：准备材料" })).toBeNull();
  expect(button("准备材料")).toBeTruthy();
  expect(fetcher.mock.calls.every(([, init]) => !init.method || init.method === "GET")).toBe(true);
});

it("后台详情返回通知时重新核对权限，撤权后不保留正文", async () => {
  const { access } = fixture();
  render(<App desktop={desktop} />);
  fireEvent.click(button("通知"));
  fireEvent.click(await screen.findByRole("button", { name: /后台已结束/ }));
  fireEvent.click(await screen.findByRole("button", { name: "查看后台执行" }));
  await screen.findByRole("button", { name: "重试" });
  fireEvent.click(button("返回通知"));
  await screen.findByRole("button", { name: "查看后台执行" });
  fireEvent.click(button("个人助理"));
  access.allowed = false;
  fireEvent.click(button("通知"));
  await waitFor(() => expect(screen.queryAllByText("后台已结束")).toHaveLength(0));
  expect(screen.queryByRole("button", { name: "查看后台执行" })).toBeNull();
});

it("仅展示未被取代的最新跟进，追问、撤销或撤权都不覆盖当前草稿", async () => {
  const report = { id: 82, kind: "followup", purpose: "report", body: "还要确认录屏环境。", created_at: time,
    read_at: null, superseded_at: null, can_reply: true, task_refs: [{ id: "t", title: "试播录屏" }],
    delivery_summary: { attempted: 0, accepted: 0, failed: 0, skipped: 0 } };
  const { fetcher } = fixture((path) => {
    if (path === "/assistant/followup-messages") return result({ next_before_id: null, items: [
      { ...report, id: 84, superseded_at: time, body: "过期跟进" },
      { ...report, id: 83, read_at: time, body: "已读跟进" }, report,
    ] });
    if (path === "/assistant/followup-messages/82") return result({ message: "已无权查看" }, 403);
  });
  render(<App desktop={desktop} />);
  const entry = await screen.findByRole("textbox", { name: "输入助理消息" }) as HTMLTextAreaElement;
  await screen.findByText(report.body);
  expect(screen.queryByText("过期跟进")).toBeNull();
  expect(screen.queryByText("已读跟进")).toBeNull();
  expect(screen.queryByRole("button", { name: "清除" })).toBeNull();
  fireEvent.change(entry, { target: { value: "留给下次的问题" } });
  fireEvent.click(button("追问"));
  expect(screen.getByTitle(report.body)).toBeTruthy();
  fireEvent.click(button("清除"));
  expect(screen.queryByTitle(report.body)).toBeNull();
  expect(entry.value).toBe("留给下次的问题");
  fireEvent.click(button("追问"));
  fireEvent.click(button("查看进展"));
  await waitFor(() => expect(screen.queryAllByText(report.body)).toHaveLength(0));
  expect(screen.queryByRole("button", { name: "清除" })).toBeNull();
  expect(entry.value).toBe("留给下次的问题");
  expect(fetcher.mock.calls.every(([, init]) => !init.method || init.method === "GET")).toBe(true);
});

it.each(["local", "external"] as const)("手机管理只对本机工作区开放，设置菜单和窄窗选择器一致 %s", async (mode) => {
  const { fetcher } = fixture((path) => {
    if (path === "/mobile-admin/access") return result({ enabled: false, addresses: [], url: null, lan_address: null, error: null });
    if (path === "/mobile-admin/devices") return result({ active: null, invitation: null });
  });
  render(<App desktop={{ ...desktop, mode }} />);
  key(",");
  await screen.findByText("本机连接表单");
  const picker = screen.getByLabelText("设置分类", { selector: "select" });
  const reads = () => fetcher.mock.calls.filter(([url]) => url.includes("/mobile-admin/"));
  expect(picker.querySelector("option[value=mobile]") !== null).toBe(mode === "local");
  expect(reads()).toHaveLength(0);
  if (mode === "external") {
    expect(screen.queryByRole("button", { name: "手机访问" })).toBeNull();
    expect(screen.queryByRole("button", { name: "连接器" })).toBeNull();
    return;
  }
  fireEvent.click(button("手机访问"));
  await waitFor(() => expect(reads()).toHaveLength(2));
  for (const [url, init] of reads()) {
    expect(url).toContain("http://127.0.0.1:31233/api/v1/mobile-admin/");
    expect(new Headers(init.headers).get("Authorization")).toBe("Bearer isolated");
  }
});

it.each(["local", "external"] as const)("仅本机可核对手机请求并显式恢复原轮，保留模型选择 %s", async (mode) => {
  const turn = { id: "original", user_message_id: "input", user_text: "按上次的方法演示", seq: 1, run_id: "first",
    episode_id: "slides", phase: "preparing", accepted_at: time, error_code: "prepare_failed", assistant_text: null,
    reply_to_notification: { notification_id: 72, title: "备份提示", body: "先核对现场投影", created_at: time } };
  const { fetcher } = fixture((path, init) => {
    if (path === "/assistant/state") return result({
      current_episode: { id: "slides", title: "演示事项" }, model_id: mode === "local" ? "desktop-chat" : "remote-model", focus: null,
      active_turn: { ...turn, can_retry_mobile: true, mobile_continue: { kind: "topic", id: "target", label: "上周的演示备份", at: time } },
      organizing: { pending: 0, failed: 0, running_batch_id: null, index_failed_turn_ids: [], index_failed_count: 0, failed_batch_ids: [] },
    });
    if (path === "/assistant/results") return result({ schema_version: 1, run_id: turn.run_id, result_sets: [], operations: [] });
    if (path === "/assistant/episodes/slides/turns") return result({ items: [turn], next_cursor: null });
    if (path === "/mobile-admin/turns/original/retry-prepare" && init.method === "POST") {
      return result({ phase: "active", turn_id: turn.id, run_id: turn.run_id });
    }
  });
  render(<App desktop={{ ...desktop, mode }} />);
  await screen.findAllByText(/按上次的方法演示/);
  const writes = () => fetcher.mock.calls.filter(([, init]) => init.method === "POST");
  expect(writes()).toHaveLength(0);
  expect(button(mode === "local" ? "sample-model" : "remote-model").classList).toContain("model-selector");
  if (mode === "external") {
    expect(screen.queryByRole("button", { name: "继续这次请求" })).toBeNull();
    expect(screen.queryByText(/上周的演示备份/)).toBeNull();
    return;
  }
  const resume = await screen.findByRole("button", { name: "继续这次请求" });
  const summary = resume.closest(".assistant-pending-request")?.textContent;
  for (const text of [turn.user_text, "上周的演示备份", "备份提示", "先核对现场投影"]) expect(summary).toContain(text);
  fireEvent.click(resume);
  await waitFor(() => expect(writes()).toHaveLength(1));
  const [[url, init]] = writes();
  expect(url).toBe("http://127.0.0.1:31233/api/v1/mobile-admin/turns/original/retry-prepare");
  expect(new Headers(init.headers).get("Authorization")).toBe("Bearer isolated");
  expect(JSON.parse(String(init.body))).toEqual({ run_id: turn.run_id });
});

it.each([false, true])("首次定位事务时详情先到，等列表返回应用时区再显示截止时间，撤权后移除。首次读取失败 %s", async (retry) => {
  let denied = false;
  let finish!: (response: Response) => void;
  const target = {
    id: "outside", title: "演示验收", status: "pending", description: "", version: 1,
    deadline: { kind: "datetime", value: "2026-11-18T08:30:00Z" },
    planning: { kind: "task", scheduled_time: null, event_time: null, related_task_id: null, time_text: "" },
  };
  fixture((path) => {
    if (path === "/personal-tasks") {
      if (denied) return result({ error: { code: "access_denied", message: "禁止访问事务" } }, 403);
      return new Promise((resolve) => { finish = resolve; });
    }
    if (path === "/personal-tasks/outside") return result(target);
    if (path === "/settings") return result({ general: { scheduler_enabled: true } });
  });
  render(<PersonalTasks onOpenNavigation={vi.fn()} focusTaskId={target.id} />);
  await screen.findByText(target.title);
  expect(screen.queryByLabelText("事务详情")).toBeNull();
  if (retry) {
    finish(result({ error: { code: "unavailable", message: "暂不可用" } }, 503));
    await screen.findByText("事务列表读取失败，请重试");
    expect(screen.queryByLabelText("事务详情")).toBeNull();
    fireEvent.click(button("重试"));
  }
  finish(result({ items: [], timezone: "Asia/Shanghai", offset: 0, total: 0, has_more: false }));
  const detail = await screen.findByLabelText("事务详情");
  expect(detail.textContent).toContain("16:30");
  expect(detail.textContent).toContain("Asia/Shanghai");
  denied = true;
  fireEvent.click(button("刷新"));
  await screen.findByText("禁止访问事务");
  expect(screen.queryByLabelText("事务详情")).toBeNull();
  expect(screen.queryByText(target.title)).toBeNull();
});

it("列表先拒权时终止定位，重试恢复后不显示旧加载状态或迟到的详情", async () => {
  let rejectList!: (response: Response) => void;
  let finishDetail!: (response: Response) => void;
  let denied = true;
  const handled = vi.fn();
  fixture((path) => {
    if (path === "/personal-tasks") {
      if (denied) return new Promise((resolve) => { rejectList = resolve; });
      return result({ items: [], timezone: "Asia/Shanghai", offset: 0, total: 0, has_more: false });
    }
    if (path === "/personal-tasks/late") return new Promise((resolve) => { finishDetail = resolve; });
    if (path === "/settings") return result({ general: { scheduler_enabled: true } });
  });
  render(<PersonalTasks onOpenNavigation={vi.fn()} focusTaskId="late" onFocusHandled={handled} />);
  await screen.findByText("正在读取关联事务…");
  rejectList(result({ error: { code: "access_denied", message: "禁止访问事务" } }, 403));
  await screen.findByText("禁止访问事务");
  denied = false;
  fireEvent.click(button("重试"));
  await waitFor(() => expect(screen.queryByText("禁止访问事务")).toBeNull());
  await act(async () => { finishDetail(result({ id: "late", title: "已失效的标题", status: "pending" })); });
  expect(screen.queryByText("正在读取关联事务…")).toBeNull();
  expect(screen.queryByText("已失效的标题")).toBeNull();
  expect(handled).toHaveBeenCalledTimes(1);
});
