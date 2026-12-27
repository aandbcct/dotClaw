import { invoke } from "@tauri-apps/api/core";
import { apiFetch, saveDesktopFile } from "./transport";

/** 下载使用同一个临时授权。外部网页交给默认浏览器，禁止替换内置页面。 */
export async function openDesktopLink(url: URL): Promise<void> {
  if (url.origin !== location.origin) {
    if (!["http:", "https:"].includes(url.protocol) || url.username || url.password) {
      throw new Error("仅支持不含登录信息的网页链接。");
    }
    await invoke("open_link", { address: url.href });
    return;
  }
  if (!/^\/api\/v1\/background\/artifacts\/[^/]+\/download$/.test(url.pathname)) {
    throw new Error("此链接无法在桌面工作区打开。");
  }
  const response = await apiFetch(url.pathname);
  if (!response.ok) throw new Error("下载失败，请检查文件是否仍然可用（HTTP " + response.status + "）。");
  const disposition = response.headers.get("content-disposition") ?? "";
  const encoded = /filename\*=utf-8''([^;]+)/i.exec(disposition)?.[1];
  const name = encoded ? decodeURIComponent(encoded) : /filename="?([^";]+)"?/i.exec(disposition)?.[1];
  await saveDesktopFile(name || "工作区文件", new Uint8Array(await response.arrayBuffer()));
}

export function handleLink(event: MouseEvent, report: (message: string) => void) {
  if (event.defaultPrevented || !(event.target instanceof Element)) return;
  const link = event.target.closest<HTMLAnchorElement>("a[href]");
  if (!link) return;
  const url = new URL(link.href, location.href);
  if (url.origin === location.origin && url.pathname === location.pathname &&
      url.search === location.search && url.hash) return;
  event.preventDefault();
  void openDesktopLink(url).catch((reason) => report(reason instanceof Error ? reason.message : String(reason)));
}
