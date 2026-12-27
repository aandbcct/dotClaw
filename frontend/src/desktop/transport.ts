import { invoke, isTauri } from "@tauri-apps/api/core";

/** 只在内置页面启动后绑定一次。切换服务使用新文档，防止迟到的旧请求写入另一个服务。 */
interface Transport {
  port: number;
  token: string;
  scope: string;
  settings?: { model: string; transcription?: string } | null;
}

let session: Transport | null = null;

export function bindDesktop({ port, token, scope, settings }: Transport): void {
  if (session) throw new Error("已有桌面连接，请重新载入工作区。");
  session = { port, token, scope, settings };
}

/** 工作区使用固定的本机路由名，界面显示用户实际配置的模型标识。 */
export function displayModel(id: string): string {
  if (session?.scope !== "local" || !session.settings) return id;
  if (id === "desktop-chat") return session.settings.model;
  if (id === "desktop-transcription" && session.settings.transcription) return session.settings.transcription;
  return id;
}

export function scopedKey(key: string): string {
  return session ? `desktop.${session.scope}.${key}` : key;
}

const maintenanceRoute = /^\/api\/v1\/operations(?:[/?#]|$)/;

export function apiFetch(path: string, init?: RequestInit): Promise<Response> {
  if (!session) {
    if (maintenanceRoute.test(path) && isTauri()) throw new Error("尚未绑定本机工作区。");
    return fetch(path, init);
  }
  const origin = `http://127.0.0.1:${session.port}`;
  const url = new URL(path, origin);
  if (url.origin !== origin || !url.pathname.startsWith("/api/v1/")) throw new Error("请求超出工作区范围。");
  if (maintenanceRoute.test(url.pathname) && !desktopLocal()) throw new Error("当前连接不允许访问运行维护。");
  const headers = new Headers(init?.headers);
  // 桌面授权只通过受保护的连接传递，网页的本机请求头不得转发。
  headers.delete("X-DotClaw-Operations");
  headers.set("Authorization", `Bearer ${session.token}`);
  return fetch(url.href, { ...init, headers, redirect: "error", credentials: "omit" });
}

export async function saveDesktopFile(name: string, bytes: Uint8Array): Promise<void> {
  await invoke("save_file", bytes, { headers: { "x-filename": encodeURIComponent(name) } });
}

export function desktopConnected(): boolean {
  return session !== null;
}

export function desktopLocal(): boolean {
  return session?.scope === "local";
}
