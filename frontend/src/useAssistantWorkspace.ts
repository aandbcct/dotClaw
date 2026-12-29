import { scopedKey } from "./desktop/transport";
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { abandonAssistantRun, ApiError, cancelAssistantRun, getAssistantRunActivity, getAssistantState, getAssistantTurns, resolveApproval, resumeDelegation, resumeRun, submitAssistantMessage, updateAssistantModel, watchRunActivity } from "./api";
import type { AssistantAccepted, AssistantHistoryTarget, AssistantMessageRequest, AssistantState, AssistantTurn, DisplayMessage, MessageExecution, RunActivity, RunPhase, StreamEvent } from "./types";

const REQUEST_KEY = "dotclaw.assistant.pending-request.v1";
const textOf = (error: unknown) => error instanceof Error ? error.message : "请求失败";
const ended = (activity: RunActivity) => !activity.committing && ["completed", "failed", "cancelled", "abandoned"].includes(activity.status) && !activity.error?.retryable;
function readPending(): AssistantMessageRequest | null {
  try {
    const raw = sessionStorage.getItem(scopedKey(REQUEST_KEY));
    if (!raw) return null;
    const value = JSON.parse(raw) as AssistantMessageRequest;
    return typeof value.client_request_id === "string" && typeof value.content === "string" ? value : null;
  } catch { return null; }
}
function phaseFor(activity: RunActivity | null): RunPhase {
  if (!activity) return "idle";
  if (activity.committing) return "running";
  if (activity.status === "cancelling") return "stopping";
  if (activity.status === "recoverable") return "recoverable";
  if (activity.status.startsWith("waiting_")) return "suspended";
  if (activity.status === "abandoned") return "cancelled";
  return activity.status as RunPhase;
}
interface LiveAnswer { content: string; reasoning: string; stage: MessageExecution["stage"]; }

/** 助理以轮次和真实运行定位，交谈段只决定当前原文范围。 */
export function useAssistantWorkspace(active = true) {
  const [state, setState] = useState<AssistantState | null>(null);
  const stateRef = useRef(state); stateRef.current = state;
  const [turns, setTurns] = useState<AssistantTurn[]>([]);
  const [before, setBefore] = useState<number | null>(null);
  const [activities, setActivities] = useState<Record<string, RunActivity>>({});
  const activitiesRef = useRef(activities); activitiesRef.current = activities;
  const [live, setLive] = useState<Record<string, LiveAnswer>>({});
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [streaming, setStreaming] = useState(false);
  const streamingRef = useRef(false);
  const [pending, setPending] = useState(readPending);
  const pendingRef = useRef(pending); pendingRef.current = pending;
  const [requestStorageError, setRequestStorageError] = useState("");
  const [abandoningRunId, setAbandoningRunId] = useState<string | null>(null);
  const stream = useRef<AbortController | null>(null);
  const observation = useRef<{ runId: string; controller: AbortController; timer?: number } | null>(null);
  const alive = useRef(true);
  const refreshVersion = useRef(0);
  const runRef = useRef<string | null>(null);
  const settledRuns = useRef(new Set<string>());
  const releaseVersion = useRef(0);
  const olderRequest = useRef(false);
  const [detached, setDetached] = useState(false);

  function savePending(value: AssistantMessageRequest | null): void {
    pendingRef.current = value; setPending(value);
    try {
      if (value) sessionStorage.setItem(scopedKey(REQUEST_KEY), JSON.stringify(value)); else sessionStorage.removeItem(scopedKey(REQUEST_KEY));
      setRequestStorageError("");
    } catch { setRequestStorageError("重试请求保存失败，请保持本页打开"); }
  }
  function stopObservation(): void {
    const prior = observation.current;
    observation.current = null;
    prior?.controller.abort();
    if (prior?.timer !== undefined) window.clearTimeout(prior.timer);
  }
  async function refresh(): Promise<void> {
    const version = ++refreshVersion.current;
    try {
      const next = await getAssistantState();
      const page = next.current_episode ? await getAssistantTurns(next.current_episode.id) : { items: [], next_cursor: null };
      if (!alive.current || version !== refreshVersion.current) return;
      const sameEpisode = stateRef.current?.current_episode?.id === next.current_episode?.id;
      stateRef.current = next; setState(next); setTurns((current) => {
        const existing = current.filter((turn) => turn.episode_id === next.current_episode?.id);
        return [...new Map([...existing, ...page.items].map((turn) => [turn.id, turn])).values()].sort((a, b) => a.seq - b.seq);
      }); setBefore((current) => sameEpisode ? current : page.next_cursor); setLoading(false);
      if (next.active_turn) {
        if (next.active_turn.phase === "preparing") {
          // 尚未建立运行，靠轮次刷新接回，避免不存在的观察目标一直占据输入位。
          stopObservation(); runRef.current = null;
        } else {
          runRef.current = next.active_turn.run_id;
          observe(next.active_turn.run_id);
        }
      } else if (!next.current_episode && !streamingRef.current) {
        stopObservation(); runRef.current = null; setDetached(false);
      } else if (runRef.current && !streamingRef.current) {
        const activity = activitiesRef.current[runRef.current];
        if (activity && ended(activity)) { stopObservation(); setDetached(false); }
      }
    } catch (failure) { if (alive.current && version === refreshVersion.current) { setError(textOf(failure)); setLoading(false); } }
  }
  function applyActivity(activity: RunActivity): void {
    const previous = activitiesRef.current[activity.run_id];
    if (previous && previous.generation === activity.generation && ((previous.control_revision || 0) > (activity.control_revision || 0) || (previous.event_sequence || 0) > (activity.event_sequence || 0))) return;
    if ((settledRuns.current.has(activity.run_id) || (previous && ended(previous))) && !ended(activity)) return;
    activitiesRef.current = { ...activitiesRef.current, [activity.run_id]: activity };
    setActivities(activitiesRef.current);
    if (activity.run_id === runRef.current) { setDetached(false); setError(""); }
    if (ended(activity)) settledRuns.current.add(activity.run_id);
    if (activity.run_id === runRef.current && ended(activity)) {
      setDetached(false); stopObservation(); void refresh();
    }
  }
  async function loadRun(runId: string): Promise<void> {
    const expectedGeneration = activitiesRef.current[runId]?.generation;
    const ownerRun = runRef.current;
    try {
      const activity = await getAssistantRunActivity(runId);
      const currentGeneration = activitiesRef.current[runId]?.generation;
      if (currentGeneration !== expectedGeneration && activity.generation !== currentGeneration) return;
      if (alive.current) applyActivity(activity);
    }
    catch (failure) { if (alive.current && runRef.current === ownerRun) setError("状态查询失败：" + textOf(failure)); }
  }
  function observe(runId: string): void {
    if (observation.current?.runId === runId || ended(activitiesRef.current[runId] || { status: "running" } as RunActivity)) return;
    stopObservation();
    const owner = { runId, controller: new AbortController(), timer: undefined as number | undefined };
    observation.current = owner;
    let attempt = 0;
    async function connect(): Promise<void> {
      if (!alive.current || observation.current !== owner) return;
      owner.controller = new AbortController();
      const known = activitiesRef.current[runId];
      try {
        await watchRunActivity(null, runId, (activity) => {
          if (observation.current !== owner || owner.controller.signal.aborted) return;
          attempt = 0; applyActivity(activity);
        }, owner.controller.signal, known?.generation ? `e${known.event_sequence || 0}-c${known.control_revision || 0}` : undefined);
      } catch (failure) {
        if (observation.current === owner && !owner.controller.signal.aborted) {
          setDetached(true); setError("运行观察连接中断：" + textOf(failure));
          await loadRun(runId);
        }
      }
      if (!alive.current || observation.current !== owner || owner.controller.signal.aborted) return;
      owner.timer = window.setTimeout(() => void connect(), Math.min(8000, 1000 * 2 ** Math.min(attempt++, 3)));
    }
    void loadRun(runId); void connect();
  }
  function accept(value: AssistantAccepted, request: AssistantMessageRequest): void {
    if (![value.episode_id, value.turn_id, value.user_message_id, value.run_id].every((item) => typeof item === "string" && item.length > 0)) throw new ApiError("助理接收确认缺少运行定位", "invalid_run_accepted", 200);
    runRef.current = value.run_id;
    // 同一输入的重复确认只接回原运行，正文仍从原文接口恢复。
    setTurns((current) => {
      const sameEpisode = current.filter((turn) => turn.episode_id === value.episode_id);
      if (sameEpisode.some((turn) => turn.id === value.turn_id)) return sameEpisode;
      return [...sameEpisode, { id: value.turn_id, seq: Math.max(0, ...sameEpisode.map((turn) => turn.seq)) + 1, episode_id: value.episode_id, user_message_id: value.user_message_id, user_text: request.content, assistant_text: null, accepted_at: new Date().toISOString(), finished_at: null, run_id: value.run_id, phase: value.phase, outcome: null, error_code: null, error_message: null, reply_to_notification: null, work_refs: [], fragment_state: "pending" }];
    });
    observe(value.run_id); void refresh();
  }
  function receive(event: StreamEvent, request?: AssistantMessageRequest, onAccepted?: () => void): void {
    if (!alive.current) return;
    const executionId = event.data.background_execution_id;
    if (typeof executionId === "string" && (event.event === "run.completed" || event.event === "run.snapshot")) {
      setTurns((current) => current.map((turn) => turn.run_id === event.data.run_id ? { ...turn, background_execution_id: executionId } : turn));
    }
    if (event.event === "run.snapshot") { applyActivity(event.data as unknown as RunActivity); return; }
    if (event.event === "run.accepted") {
      if (request) { accept(event.data as unknown as AssistantAccepted, request); onAccepted?.(); }
      return;
    }
    const runId = typeof event.data.run_id === "string" ? event.data.run_id : runRef.current;
    if (!runId || runId !== runRef.current) return;
    // 终态快照可能早于最终正文到达，仍接收completed正文，但不再追加token或退回等待。
    if (settledRuns.current.has(runId) && event.event !== "run.completed") return;
    if (event.event === "message.delta") {
      const content = typeof event.data.content === "string" ? event.data.content : "";
      const reasoning = event.data.kind === "reasoning_delta";
      setLive((current) => {
        const prior = current[runId] || { content: "", reasoning: "", stage: "processing" };
        return { ...current, [runId]: { content: prior.content + (reasoning ? "" : content), reasoning: prior.reasoning + (reasoning ? content : ""), stage: reasoning ? "thinking" : "responding" } };
      });
    } else if (["run.completed", "run.failed", "run.cancelled", "run.suspended"].includes(event.event)) {
      const failure = event.data.error as { retryable?: boolean } | undefined;
      if (event.event !== "run.suspended" && !failure?.retryable) settledRuns.current.add(runId);
      const final = event.data.final_message as { content?: string } | undefined;
      const stage = event.event === "run.completed" ? "completed" : event.event === "run.cancelled" ? "cancelled" : event.event === "run.failed" ? "failed" : event.data.status === "recoverable" ? "recoverable" : event.data.status === "waiting_delegation" ? "waiting_delegation" : event.data.status === "cancelling" ? "stopping" : event.data.status === "running" ? "processing" : "waiting_approval";
      setLive((current) => ({ ...current, [runId]: { content: final?.content ?? current[runId]?.content ?? "", reasoning: current[runId]?.reasoning || "", stage } }));
      void loadRun(runId); void refresh();
    } else if (event.event === "stream.error") {
      setDetached(true); setError("消息连接异常，请查询运行状态或按原请求重试");
    }
  }
  async function runStream(operation: (callback: (event: StreamEvent) => void, signal: AbortSignal) => Promise<void>, request?: AssistantMessageRequest, onAccepted?: () => void): Promise<void> {
    if (streamingRef.current) return;
    streamingRef.current = true; setStreaming(true); setError(""); setDetached(false);
    const controller = new AbortController(); stream.current = controller;
    try { await operation((event) => receive(event, request, onAccepted), controller.signal); }
    catch (failure) {
      if (!controller.signal.aborted) {
        setError(textOf(failure));
        setDetached(!(failure instanceof ApiError && failure.status >= 400 && failure.status < 500));
        if (request && failure instanceof ApiError) {
          const rejectedReference = request.reply_to_notification_id !== undefined && [403, 422].includes(failure.status);
          if ([400, 404].includes(failure.status) || rejectedReference) savePending(null);
        }
      }
    }
    finally {
      if (stream.current === controller) stream.current = null;
      streamingRef.current = false;
      if (alive.current) { setStreaming(false); await refresh(); if (runRef.current) await loadRun(runRef.current); }
    }
  }
  async function send(content: string, replyTo?: number, continueRef?: AssistantHistoryTarget, onAccepted?: () => void): Promise<void> {
    const running = runRef.current ? activitiesRef.current[runRef.current] : null;
    if (streamingRef.current || stateRef.current?.active_turn || pendingRef.current || (runRef.current && (!running || !ended(running)))) return;
    const request: AssistantMessageRequest = { client_request_id: crypto.randomUUID(), content, ...(replyTo === undefined ? {} : { reply_to_notification_id: replyTo }), ...(continueRef ? { continue_ref: continueRef } : {}) };
    savePending(request); runRef.current = null;
    await runStream((callback, signal) => submitAssistantMessage(request, callback, signal), request, () => { savePending(null); onAccepted?.(); });
  }
  async function retry(onAccepted?: () => void): Promise<void> {
    const request = pendingRef.current;
    if (!request || streamingRef.current) return;
    await runStream((callback, signal) => submitAssistantMessage(request, callback, signal), request, () => { savePending(null); onAccepted?.(); });
  }
  async function control(runId: string, action: "approve" | "reject" | "delegation" | "resume"): Promise<void> {
    const activity = activitiesRef.current[runId];
    if (streamingRef.current || runRef.current !== runId || !activity || activity.committing || !["waiting_approval", "waiting_delegation", "recoverable"].includes(activity.status)) return;
    await runStream((callback, signal) => {
      if ((action === "approve" || action === "reject") && activity.approval_id) return resolveApproval(activity.approval_id, action === "approve", callback, signal);
      if (action === "delegation" && activity.child_run_id) return resumeDelegation(activity.child_run_id, callback, signal);
      return resumeRun(runId, callback, signal);
    });
  }
  async function stop(): Promise<void> {
    if (!runRef.current) return;
    try { await cancelAssistantRun(runRef.current); await loadRun(runRef.current); }
    catch (failure) { setError("停止请求失败：" + textOf(failure)); }
  }
  async function abandon(runId: string): Promise<void> {
    if (streamingRef.current || abandoningRunId || runRef.current !== runId || activitiesRef.current[runId]?.status !== "recoverable" || activitiesRef.current[runId]?.committing) return;
    setAbandoningRunId(runId);
    try { applyActivity(await abandonAssistantRun(runId)); await refresh(); }
    catch (failure) { setError("放弃结果待确认：" + textOf(failure)); await loadRun(runId); }
    finally { setAbandoningRunId(null); }
  }
  async function older(): Promise<void> {
    const id = stateRef.current?.current_episode?.id;
    if (!id || !before || olderRequest.current) return;
    const version = releaseVersion.current;
    olderRequest.current = true;
    try {
      const page = await getAssistantTurns(id, before);
      if (version !== releaseVersion.current || stateRef.current?.current_episode?.id !== id) return;
      setTurns((current) => [...new Map([...page.items, ...current].map((turn) => [turn.id, turn])).values()].sort((a, b) => a.seq - b.seq)); setBefore(page.next_cursor);
    } catch (failure) { if (alive.current && stateRef.current?.current_episode?.id === id) setError(textOf(failure)); }
    finally { olderRequest.current = false; }
  }
  async function setModel(model: string): Promise<void> {
    await updateAssistantModel(model); await refresh();
  }
  useEffect(() => {
    alive.current = true;
    const refreshOnFocus = () => { if (document.visibilityState === "visible") void refresh(); };
    const timer = window.setInterval(refreshOnFocus, 15000);
    const recheck = () => { maskSources(); refreshOnFocus(); };
    window.addEventListener("dotclaw:source-change", recheck);
    window.addEventListener("focus", recheck); window.addEventListener("online", recheck); document.addEventListener("visibilitychange", recheck);
    return () => { window.removeEventListener("dotclaw:source-change", recheck); alive.current = false; window.clearInterval(timer); stopObservation(); stream.current?.abort(); window.removeEventListener("focus", recheck); window.removeEventListener("online", recheck); document.removeEventListener("visibilitychange", recheck); };
  }, []);
  function maskSources() {
    releaseVersion.current++;
    refreshVersion.current++;
    setTurns((items) => items.map((turn) => turn.requires_recheck || turn.reply_to_notification
      ? { ...turn, reply_to_notification: null, assistant_text: turn.requires_recheck ? "正在核实回答依据" : turn.assistant_text }
      : turn));
  }
  useLayoutEffect(() => {
    maskSources();
    if (active || !stateRef.current) void refresh();
  }, [active]);
  useEffect(() => {
    const remaining = state?.episode_idle_remaining_ms;
    if (remaining == null) return;
    // 到点重新核对服务端状态，其他页面可能已接续本段或有运行正在等审批。
    const timer = window.setTimeout(() => void refresh(), remaining);
    return () => window.clearTimeout(timer);
  }, [state]);
  const messages = useMemo<DisplayMessage[]>(() => turns.flatMap((turn) => {
    const answer = live[turn.run_id];
    const activity = activities[turn.run_id];
    const stage = turn.phase === "ended" ? turn.outcome || "completed" : activity ? activity.status === "abandoned" ? "abandoned" : activity.status === "waiting_delegation" ? "waiting_delegation" : activity.status === "waiting_approval" ? "waiting_approval" : activity.status === "recoverable" ? "recoverable" : activity.status === "cancelling" ? "stopping" : answer?.stage || "processing" : answer?.stage || "processing";
    return [
      { id: turn.user_message_id, role: "user", content: turn.user_text, created_at: turn.accepted_at, reply_to_notification: turn.reply_to_notification },
      { id: `answer:${turn.id}`, role: "assistant", related_work: turn.related_work, background_execution_id: turn.background_execution_id, content: turn.assistant_text ?? answer?.content ?? "", reasoning: turn.requires_recheck ? "" : answer?.reasoning || "", created_at: turn.finished_at || turn.accepted_at, run_ids: [turn.run_id], pending: turn.phase !== "ended" && streaming, execution: { stage, submittedText: turn.user_text, statusError: "", error: turn.error_message ? { code: turn.error_code || "run_failed", message: turn.error_message } : activity?.error || null } },
    ];
  }), [turns, live, activities, streaming]);
  const activeRunId = state?.active_turn?.run_id || runRef.current;
  const activity = activeRunId ? activities[activeRunId] || null : null;
  const phase: RunPhase = streaming ? "running" : activity ? phaseFor(activity) : state?.active_turn ? "running" : "idle";
  return { state, messages, activities, activity, phase, activeRunId, activeMessageId: state?.active_turn ? `answer:${state.active_turn.id}` : null, abandoningRunId, loading, error: error || requestStorageError, detached, streaming, pending, before, busy: streaming || Boolean(state?.active_turn) || Boolean(activeRunId && (!activity || !ended(activity))) || pending !== null || abandoningRunId !== null, refresh: async () => { setError(""); await refresh(); }, send, retry, stop, abandon, control, loadRun, older, setModel };
}
