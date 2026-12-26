import { afterEach, describe, expect, it, vi } from "vitest";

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
