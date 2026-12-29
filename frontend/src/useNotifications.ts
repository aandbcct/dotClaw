import { useCallback, useEffect, useRef, useState } from "react";
import { claimNotificationDelivery, getNotificationCapabilities, getNotificationChanges, listNotifications,
  listPendingBackgroundNotifications, listPendingFollowupNotifications, reportNotificationDelivery, verifyFollowupDelivery } from "./api";
import type { NotificationDeliveryPort } from "./notificationDelivery";
import type { NotificationCapabilities, NotificationItem } from "./types";

export function useNotifications(delivery: NotificationDeliveryPort, onNavigate: (item: NotificationItem) => void) {
  const [unreadCount, setUnreadCount] = useState(0);
  const [connectionError, setConnectionError] = useState("");
  const [capabilityError, setCapabilityError] = useState("");
  const [permission, setPermission] = useState(delivery.permission());
  const [permissionPending, setPermissionPending] = useState(false);
  const [permissionError, setPermissionError] = useState("");
  const [revision, setRevision] = useState(0);
  const [capabilities, setCapabilities] = useState<NotificationCapabilities | null>(null);
  const capabilitiesRef = useRef(capabilities);
  const cursor = useRef(0);
  const started = useRef(false);
  const navigating = useRef(onNavigate);
  const busy = useRef(false);
  navigating.current = onNavigate;
  capabilitiesRef.current = capabilities;
  const refresh = useCallback(async () => { const page = await listNotifications({ limit: 1 }); setUnreadCount(page.unread_count); return page; }, []);
  const enableSystemNotifications = useCallback(async () => {
    if (capabilities === null || capabilities.native_enabled) return;
    setPermissionPending(true); setPermissionError("");
    try { const value = await delivery.requestPermission(); setPermission(value); if (value === "granted") { const page = await refresh(); cursor.current = page.watermark; started.current = true; } }
    catch (error) { setPermissionError(error instanceof Error ? error.message : "无法启用系统通知"); }
    finally { setPermissionPending(false); }
  }, [capabilities, delivery, refresh]);
  useEffect(() => {
    let disposed = false;
    let readingCapabilities = false;
    async function readCapabilities() {
      if (capabilitiesRef.current || readingCapabilities) return;
      readingCapabilities = true;
      try {
        const value = await getNotificationCapabilities();
        if (disposed) return;
        capabilitiesRef.current = value;
        setCapabilities(value); setCapabilityError("");
      } catch (error) {
        if (!disposed) setCapabilityError(error instanceof Error ? error.message : "读取通知能力失败");
      } finally { readingCapabilities = false; }
    }
    let timer = 0;
    let previousPoll = Date.now();
    let lastRevision = previousPoll;
    let wasDisconnected = false;
    const controller = new AbortController();
    async function deliverNew(item: NotificationItem | { id: number; kind: "followup" }) {
      if (capabilitiesRef.current === null || capabilitiesRef.current.native_enabled) return;
      if (delivery.permission() !== "granted") return;
      const claim = await claimNotificationDelivery(item.id);
      if (!claim || disposed) return;
      if (item.kind === "followup") {
        const verified = await verifyFollowupDelivery(item.id, claim.claim_id);
        if (!verified.can_deliver || !verified.item) return;
        item = verified.item;
      }
      if (disposed) return;
      const current = item;
      try { await delivery.deliver(current, () => navigating.current(current)); }
      catch (error) { await reportNotificationDelivery(item.id, claim.claim_id, "failed", error instanceof Error ? error.message : "浏览器通知失败"); return; }
      await reportNotificationDelivery(item.id, claim.claim_id, "accepted", null);
    }
    async function deliverPending() {
      if (capabilitiesRef.current === null || capabilitiesRef.current.native_enabled || delivery.permission() !== "granted") return;
      for (const list of [listPendingBackgroundNotifications, listPendingFollowupNotifications]) {
        const page = await list(100, controller.signal);
        for (const item of page.items) {
          if (disposed) return;
          await deliverNew(item);
        }
      }
    }
    async function poll() {
      void readCapabilities();
      if (disposed || busy.current) return;
      busy.current = true;
      try {
        const now = Date.now();
        const restart = !started.current || wasDisconnected || now - previousPoll > 30000;
        // 已有消息被取代、权限收回时可能没有新的通知 ID。
        let changed = now - lastRevision >= 15000;
        if (restart) {
          const page = await listNotifications({ limit: 1 }, controller.signal);
          changed = started.current;
          cursor.current = page.watermark;
          setUnreadCount(page.unread_count);
          started.current = true;
          wasDisconnected = false;
        }
        let more = !restart;
        while (more && !disposed) {
          const page = await getNotificationChanges(cursor.current, controller.signal);
          // 同一后台执行的新提示沿用通知 ID，更新水位时也要重读站内列表。
          if (page.items.length || page.watermark !== cursor.current) {
            changed = true;
            for (const item of page.items) {
              if (item.id > cursor.current && item.kind !== "background" && item.kind !== "followup") await deliverNew(item);
            }
          }
          cursor.current = page.next_after_id; setUnreadCount(page.unread_count); more = page.has_more;
        }
        if (changed) {
          setRevision((value) => value + 1);
          lastRevision = now;
        }
        await deliverPending();
        previousPoll = now; setConnectionError("");
      } catch (error) { if (!disposed && !controller.signal.aborted) { wasDisconnected = true; setConnectionError(error instanceof Error ? error.message : "通知连接中断"); } }
      finally { busy.current = false; }
    }
    void poll(); timer = window.setInterval(() => void poll(), 5000);
    return () => { disposed = true; controller.abort(); window.clearInterval(timer); };
  }, [delivery]);
  return { unreadCount, connectionError: connectionError || capabilityError, permission, permissionPending, permissionError, revision, capabilities, enableSystemNotifications, refresh };
}
