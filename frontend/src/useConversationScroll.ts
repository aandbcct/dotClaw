import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { scopedKey } from "./desktop/transport";
import type { DisplayMessage } from "./types";

/** 只在用户仍停留底部时跟随流式输出，回看历史时保留阅读位置。 */
export function useConversationScroll(sessionId: string | undefined, messages: DisplayMessage[], desktopVisible?: boolean) {
  const conversationRef = useRef<HTMLElement>(null);
  const following = useRef(true);
  const [readingError, setReadingError] = useState("");
  const locationKey = desktopVisible && sessionId?.startsWith("assistant:personal:") ? scopedKey("dotclaw.anchor." + sessionId) : null;
  const previousSession = useRef(sessionId);
  const positions = useRef(new Map<string, number>());
  const [awayFromBottom, setAwayFromBottom] = useState(false);
  const [hasNewContent, setHasNewContent] = useState(false);

  function scrollToBottom(): void {
    following.current = true;
    if (desktopVisible && sessionId) positions.current.delete(sessionId);
    const element = conversationRef.current;
    if (element) element.scrollTop = element.scrollHeight;
    setAwayFromBottom(false);
    setHasNewContent(false);
  }

  function onScroll(): void {
    const element = conversationRef.current;
    if (!element || desktopVisible === false) return;
    const nearBottom = element.scrollHeight - element.scrollTop - element.clientHeight < 48;
    if (desktopVisible && sessionId && element.clientHeight) {
      if (nearBottom) positions.current.delete(sessionId);
      else positions.current.set(sessionId, element.scrollTop);
    }
    if (locationKey && element.clientHeight) {
      const top = element.getBoundingClientRect().top;
      const articles = Array.from(element.querySelectorAll<HTMLElement>("article.message[id]"));
      const index = articles.findIndex((article) => article.getBoundingClientRect().bottom > top);
      const first = articles[index];
      try {
        if (nearBottom) localStorage.removeItem(locationKey);
        else if (first) localStorage.setItem(locationKey, JSON.stringify({
          id: first.id, offset: first.getBoundingClientRect().top - top,
          neighbors: [articles[index + 1]?.id, articles[index - 1]?.id].filter(Boolean),
        }));
      } catch { setReadingError("阅读位置未保存"); }
    }
    following.current = nearBottom;
    setAwayFromBottom(!nearBottom);
    if (nearBottom) setHasNewContent(false);
  }

  useLayoutEffect(() => {
    // 仅在桌面会话的消息加载完毕后还原，隐藏和加载时的空列表不会覆盖阅读位置。
    if (desktopVisible === false) {
      previousSession.current = undefined;
      return;
    }
    if (previousSession.current !== sessionId) {
      previousSession.current = sessionId;
      if (locationKey && messages.length && conversationRef.current) {
        const element = conversationRef.current;
        try {
          const data = localStorage.getItem(locationKey);
          if (data) {
            const anchor = JSON.parse(data);
            const target = [anchor.id, ...anchor.neighbors].map((id) => document.getElementById(id)).find((node) => node && element.contains(node));
            if (target?.id !== anchor.id) setReadingError("原消息不在当前页，已定位到附近可见内容");
            if (target) {
              following.current = false;
              element.scrollTop += target.getBoundingClientRect().top - element.getBoundingClientRect().top - anchor.offset;
              setAwayFromBottom(true);
              return;
            }
          }
        } catch { setReadingError("无法读取上次阅读位置"); }
      }
      const top = desktopVisible && sessionId ? positions.current.get(sessionId) : undefined;
      if (top !== undefined && conversationRef.current) {
        following.current = false;
        conversationRef.current.scrollTop = top;
        setAwayFromBottom(true);
        setHasNewContent(false);
        return;
      }
      following.current = true;
    }
    if (following.current) scrollToBottom();
    else setHasNewContent(true);
  }, [sessionId, messages, desktopVisible]);

  useEffect(() => {
    const element = conversationRef.current;
    if (!element || desktopVisible === false) return;
    // 过程展开、思考折叠和步骤增长也遵循原本的阅读位置，不强制滚到底部。
    const changed = () => { if (following.current) element.scrollTop = element.scrollHeight; else setHasNewContent(true); };
    const observer = new MutationObserver(changed);
    observer.observe(element, { subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ["open"] });
    return () => observer.disconnect();
  }, [sessionId, desktopVisible]);

  return { conversationRef, onScroll, scrollToBottom, awayFromBottom, hasNewContent, readingError };
}
