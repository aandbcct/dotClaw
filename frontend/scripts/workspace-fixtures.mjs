// 工作台启动时同时读取助理和通知，不能让这些请求落入会话详情夹具。
const startupResponses = new Map([
  ["/api/v1/assistant/state", {
    current_episode: null, episode_idle_remaining_ms: null, active_turn: null, focus: null, model_id: "fake-model",
    organizing: {
      pending: 0, failed: 0, running_batch_id: null, failed_batch_ids: [], blocked_batch_id: null,
      blocked_reason: null, index_failed_turn_ids: [], index_failed_count: 0,
    },
  }],
  ["/api/v1/assistant/followup-messages", { items: [], next_before_id: null, next_after_id: null }],
  ["/api/v1/notifications/capabilities", { system_channel: "browser", native_enabled: false, native_error: null }],
  ["/api/v1/notifications", { items: [], next_before_id: null, unread_count: 0, watermark: 0 }],
  ["/api/v1/notifications/changes", { items: [], next_after_id: 0, has_more: false, unread_count: 0, watermark: 0 }],
]);

export function workspaceFixture(request) {
  if (request.method() !== "GET") return;
  const { pathname } = new URL(request.url());
  // 这些用例通过 activity 复查运行状态，观察流正常关闭后触发复查。
  if (/^\/api\/v1\/sessions\/[^/]+\/runs\/[^/]+\/events$/.test(pathname)) {
    return { contentType: "text/event-stream", body: ": fixture\n\n" };
  }
  const json = startupResponses.get(pathname);
  if (json) return { json };
}
