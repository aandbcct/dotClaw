import { afterEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";

const invoke = vi.hoisted(() => vi.fn());
vi.mock("@tauri-apps/api/core", () => ({ invoke }));

afterEach(() => {
  vi.unstubAllGlobals();
  vi.resetModules();
  vi.clearAllMocks();
  localStorage.clear();
  sessionStorage.clear();
});

describe("桌面请求边界", () => {
  it("保留浏览器的相对路径和旧存储键", async () => {
    const fetch = vi.fn().mockResolvedValue(new Response("ok"));
    vi.stubGlobal("fetch", fetch);
    const { apiFetch, scopedKey } = await import("./transport");
    await apiFetch("/api/v1/options");
    expect(fetch).toHaveBeenCalledWith("/api/v1/options", undefined);
    expect(scopedKey("dotclaw.drafts")).toBe("dotclaw.drafts");
  });

  it("流式请求保留方法和游标，每个文档只能绑定一个受管服务", async () => {
    const fetch = vi.fn().mockResolvedValue(new Response("ok"));
    vi.stubGlobal("fetch", fetch);
    const { apiFetch, bindDesktop, scopedKey } = await import("./transport");
    const session = { port: 2345, scope: "scope1", token: "temporary" };
    bindDesktop(session);
    expect(scopedKey("dotclaw.drafts")).toBe("desktop.scope1.dotclaw.drafts");
    expect(() => bindDesktop({ ...session, port: 4567 })).toThrow("已有桌面连接");
    const signal = new AbortController().signal;
    await apiFetch("/api/v1/events?after=3", { method: "POST", body: "request", signal,
      headers: { "Last-Event-ID": "event-2", Authorization: "other" } });
    const [url, init] = fetch.mock.calls[0];
    expect(url).toBe("http://127.0.0.1:2345/api/v1/events?after=3");
    expect(init).toMatchObject({ method: "POST", body: "request", redirect: "error", credentials: "omit", signal });
    expect(init.headers.get("Authorization")).toBe("Bearer temporary");
    expect(init.headers.get("Last-Event-ID")).toBe("event-2");
    for (const path of ["//malicious.invalid/api/v1/", "/api/v1/../../private", "https://example.com/api/v1/"]) {
      expect(() => apiFetch(path)).toThrow("超出工作区范围");
    }
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it("同一连接双工作区交替编辑和单侧清空后可重载，与网页和其他连接隔离", async () => {
    const open = async (scope: string) => {
      vi.resetModules();
      const { bindDesktop } = await import("./transport");
      bindDesktop({ port: 31215, token: "ephemeral", scope });
      const { useDraft } = await import("../useDraft");
      return renderHook(() => ({ chat: useDraft("s1"), assistant: useDraft("assistant:personal") }));
    };
    localStorage.setItem("dotclaw.drafts", '{"s1":"网页草稿"}');
    const first = await open("local");
    expect(first.result.current.chat.draft).toBe("");
    act(() => first.result.current.chat.setDraft("普通聊天"));
    act(() => first.result.current.assistant.setDraft("助理事项"));
    act(() => first.result.current.chat.setDraft("普通聊天修改"));
    first.unmount();
    const remote = await open("account-a");
    expect(remote.result.current.chat.draft).toBe("");
    expect(remote.result.current.assistant.draft).toBe("");
    act(() => remote.result.current.assistant.setDraft("另一份记录"));
    remote.unmount();
    const local = await open("local");
    expect(local.result.current.chat.draft).toBe("普通聊天修改");
    expect(local.result.current.assistant.draft).toBe("助理事项");
    act(() => local.result.current.chat.setDraft(""));
    local.unmount();
    const last = await open("local");
    expect(last.result.current.chat.draft).toBe("");
    expect(last.result.current.assistant.draft).toBe("助理事项");
    last.unmount();
    const again = await open("account-a");
    expect(again.result.current.assistant.draft).toBe("另一份记录");
    expect(localStorage.getItem("dotclaw.drafts")).toBe('{"s1":"网页草稿"}');
  });

  it("附件原件下载和删除复用当前连接与授权，转写模型显示真实标识", async () => {
    const fetch = vi.fn().mockResolvedValueOnce(new Response("附件正文")).mockResolvedValueOnce(new Response(null, { status: 204 }));
    vi.stubGlobal("fetch", fetch);
    const { bindDesktop, displayModel } = await import("./transport");
    bindDesktop({ port: 31215, token: "temporary", scope: "local", settings: { model: "chat", transcription: "speech" } });
    expect(displayModel("desktop-transcription")).toBe("speech");
    const { downloadMedia, deleteMedia } = await import("../api");
    const { signal } = new AbortController();
    expect(await (await downloadMedia("s1", "attachment", signal)).text()).toBe("附件正文");
    await deleteMedia("s1", "attachment", true, signal);
    expect(fetch).toHaveBeenCalledTimes(2);
    for (const [url, init] of fetch.mock.calls) {
      expect(url).toBe("http://127.0.0.1:31215/api/v1/media/items/attachment/file?owner=s1");
      expect(init.headers.get("Authorization")).toBe("Bearer temporary");
      expect(init.redirect).toBe("error");
    }
    expect(fetch.mock.calls[1][1].method).toBe("DELETE");
  });

  it("切换工作区后重新载入只找回同一分区的偏好和请求记录", async () => {
    const load = async (scope: string) => {
      vi.resetModules();
      const { bindDesktop, scopedKey } = await import("./transport");
      bindDesktop({ port: 1234, token: "short-lived", scope });
      const { readPreference, writePreference } = await import("../preferences");
      return { readPreference, writePreference, pending: scopedKey("pending"), drafts: scopedKey("dotclaw.drafts") };
    };
    const local = await load("local");
    local.writePreference("dotclaw.pins.v1", ["local-session"]);
    sessionStorage.setItem(local.pending, "local-request");
    localStorage.setItem(local.drafts, "local-draft");
    const remote = await load("account-a");
    expect(remote.readPreference("dotclaw.pins.v1", [])).toEqual([]);
    expect(sessionStorage.getItem(remote.pending)).toBeNull();
    expect(localStorage.getItem(remote.drafts)).toBeNull();
    remote.writePreference("dotclaw.pins.v1", ["remote-session"]);
    sessionStorage.setItem(remote.pending, "remote-request");
    localStorage.setItem(remote.drafts, "remote-draft");
    const restored = await load("local");
    expect(restored.readPreference("dotclaw.pins.v1", [])).toEqual(["local-session"]);
    expect(sessionStorage.getItem(restored.pending)).toBe("local-request");
    expect(localStorage.getItem(restored.drafts)).toBe("local-draft");
  });

  it("下载走受保护接口并把原始字节和中文文件名交给保存对话框", async () => {
    const fetch = vi.fn().mockResolvedValue(new Response(new Uint8Array([0, 127, 255]), {
      headers: { "content-disposition": "attachment; filename*=utf-8''%E7%A8%BF.txt" },
    }));
    vi.stubGlobal("fetch", fetch);
    const { bindDesktop } = await import("./transport");
    const { openDesktopLink } = await import("./links");
    bindDesktop({ port: 1234, token: "short", scope: "local" });
    await openDesktopLink(new URL("/api/v1/background/artifacts/a/download", location.origin));
    expect(fetch.mock.calls[0][1].headers.get("authorization")).toBe("Bearer short");
    expect(invoke).toHaveBeenCalledWith("save_file", new Uint8Array([0, 127, 255]), { headers: { "x-filename": "%E7%A8%BF.txt" } });
    await openDesktopLink(new URL("https://example.org/source"));
    expect(invoke).toHaveBeenCalledWith("open_link", { address: "https://example.org/source" });
    await expect(openDesktopLink(new URL("file:///private.txt"))).rejects.toThrow("仅支持");
    await expect(openDesktopLink(new URL("/api/v1/options", location.origin))).rejects.toThrow("无法");
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(invoke).toHaveBeenCalledTimes(2);
  });
});
