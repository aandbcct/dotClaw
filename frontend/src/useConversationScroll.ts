import { useEffect, useLayoutEffect, useRef, useState } from "react";
import type { DisplayMessage } from "./types";

/** 只在用户仍停留底部时跟随流式输出，回看历史时保留阅读位置。 */
export function useConversationScroll(sessionId: string | undefined, messages: DisplayMessage[], desktopVisible?: boolean) {
  const conversationRef = useRef<HTMLElement>(null);
  const following = useRef(true);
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

  return { conversationRef, onScroll, scrollToBottom, awayFromBottom, hasNewContent };
}
