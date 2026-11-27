import { useCallback, useEffect, useState, type FormEvent, type MouseEvent } from "react";
import { ApiError, getTaskFollowup, recordTaskFollowupFeedback, retryTaskFollowup, setTaskFollowup, stopTaskFollowup } from "./api";
import type { AssistantOperationResult, FollowupDetail, FollowupFeedbackRequest, FollowupRetryRequest, FollowupSetRequest, FollowupStopRequest, PersonalTaskStatus } from "./types";

interface PendingAction { requestId: string; label: string; send: () => Promise<AssistantOperationResult>; }

export function FollowupDetails({ taskId, taskVersion, taskStatus, timezone, schedulerEnabled, onChanged }: {
  taskId: string;
  taskVersion: number;
  taskStatus: PersonalTaskStatus;
  timezone: string;
  schedulerEnabled: boolean | null;
  onChanged: () => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const [loading, setLoading] = useState(false);
  const [detail, setDetail] = useState<FollowupDetail | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState("");
  const [conflict, setConflict] = useState(false);
  const [busy, setBusy] = useState(false);
  const [retryAction, setRetryAction] = useState<PendingAction | null>(null);
  const [editingAgreement, setEditingAgreement] = useState(false);
  const [agreement, setAgreement] = useState("");
  const [report, setReport] = useState<FollowupFeedbackRequest["report"]>("updated");
  const [summary, setSummary] = useState("");
  const [blocker, setBlocker] = useState("");

  const reload = useCallback(async (resetPending = true) => {
    setLoading(true);
    setError("");
    try {
      const response = await getTaskFollowup(taskId);
      setDetail(response.followup);
      setAgreement(response.followup?.arrangement?.agreement || "");
      setLoaded(true);
      setConflict(false);
      if (resetPending) setRetryAction(null);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "读取跟进失败");
    } finally {
      setLoading(false);
    }
  }, [taskId]);

  useEffect(() => { if (expanded && !loaded) void reload(); }, [expanded, loaded, reload]);

  async function runAction(action: PendingAction): Promise<void> {
    setBusy(true);
    setError("");
    try {
      const result = await action.send();
      if (result.outcome === "failed") {
        const code = result.error?.code || "execution_error";
        setConflict(code === "version_conflict" || code === "key_conflict");
        setError(result.error?.message || "跟进操作失败");
        setRetryAction(null);
        return;
      }
      setRetryAction(null);
      setEditingAgreement(false);
      setSummary("");
      setBlocker("");
      await reload(false);
      onChanged();
    } catch (reason) {
      const apiError = reason instanceof ApiError ? reason : null;
      setConflict(apiError?.status === 409);
      setError(reason instanceof Error ? reason.message : "跟进操作未确认");
      if (apiError && apiError.status >= 400 && apiError.status < 500) {
        setRetryAction(null);
      } else {
        setRetryAction(action);
      }
    } finally {
      setBusy(false);
    }
  }

  function submitAction(label: string, sendWithId: (requestId: string) => Promise<AssistantOperationResult>): void {
    const action: PendingAction = { requestId: crypto.randomUUID(), label, send: () => sendWithId(action.requestId) };
    void runAction(action);
  }

  function saveAgreement(event: FormEvent<HTMLFormElement>): void {
    event.preventDefault();
    const text = agreement.trim();
    const arrangement = detail?.arrangement || null;
    if (!text) return;
    submitAction("保存跟进约定", (requestId) => {
      const input: FollowupSetRequest = {
        task_id: taskId,
        expected_task_version: detail?.task.version ?? taskVersion,
        expected_followup_version: arrangement?.version ?? null,
        agreement: text,
        remove_checkpoint_ids: [],
        source_quote: text,
        request_id: requestId,
      };
      return setTaskFollowup(taskId, input);
    });
  }

  function stop(event: MouseEvent<HTMLButtonElement>): void {
    event.preventDefault();
    if (!detail?.arrangement) return;
    submitAction("停止跟进", (requestId) => {
      const input: FollowupStopRequest = {
        task_id: taskId,
        expected_task_version: detail.task.version,
        expected_followup_version: detail.arrangement!.version,
        source_quote: "",
        request_id: requestId,
      };
      return stopTaskFollowup(taskId, input);
    });
  }

  function sendFeedback(event: React.FormEvent<HTMLFormElement>): void {
    event.preventDefault();
    const text = summary.trim();
    if (!detail?.arrangement || !text) return;
    submitAction("记录进展", (requestId) => {
      const input: FollowupFeedbackRequest = {
        task_id: taskId,
        expected_task_version: detail.task.version,
        expected_followup_version: detail.arrangement!.version,
        report,
        source_quote: text,
        summary: text,
        request_id: requestId,
        ...(blocker.trim() ? { blocker: blocker.trim() } : {}),
      };
      return recordTaskFollowupFeedback(taskId, input);
    });
  }

  function retryFailed(): void {
    if (!detail?.arrangement) return;
    submitAction("重试检查", (requestId) => {
      const input: FollowupRetryRequest = {
        task_id: taskId,
        expected_task_version: detail.task.version,
        expected_followup_version: detail.arrangement!.version,
        request_id: requestId,
      };
      return retryTaskFollowup(taskId, input);
    });
  }

  const arrangement = detail?.arrangement || null;
  const next = arrangement?.checkpoints[0];
  const retrying = retryAction !== null;
  const isEnded = taskStatus === "completed" || taskStatus === "cancelled";

  return <section className="followup-details">
    <button className="followup-details__toggle" type="button" aria-expanded={expanded} onClick={() => setExpanded((value) => !value)}>
      {expanded ? "收起跟进" : "跟进设置"}
    </button>
    {expanded && <div className="followup-details__content">
      {schedulerEnabled === false && <p className="followup-details__notice" role="status">调度器已关闭。当前可读取和修改跟进，但后台检查暂不会运行。</p>}
      {loading && !loaded && <p role="status">正在读取跟进…</p>}
      {error && <p className="followup-details__error" role="alert">{error}{conflict && <span> 请刷新后按最新版本重试。</span>}</p>}
      {conflict && <button type="button" disabled={busy} onClick={() => void reload()}>刷新最新状态</button>}
      {loaded && detail && <>
        {arrangement ? <>
          <p className="followup-details__status">{arrangement.status === "active" ? "主动跟进已开启" : "主动跟进已停止"}{arrangement.status === "stopped" && arrangement.stop_reason === "task_ended" ? "（事务已结束）" : ""}</p>
          <p><strong>约定：</strong>{arrangement.agreement}</p>
          {detail.progress && <div className="followup-details__fact"><strong>最近进展</strong><p>{detail.progress.summary}</p>{detail.progress.blocker && <p><strong>阻碍：</strong>{detail.progress.blocker}</p>}</div>}
          {next && <p><strong>下次检查：</strong>{new Date(next.at).toLocaleString("zh-CN", { timeZone: timezone, dateStyle: "medium", timeStyle: "short" })} · {next.purpose}</p>}
          {!next && arrangement.status === "active" && <p>当前没有排定的下一次检查，等待新的进展或安排。</p>}
          {detail.recent_contacts[0] && <p className="followup-details__fact"><strong>最近联系：</strong>{new Date(detail.recent_contacts[0].created_at).toLocaleString("zh-CN", { timeZone: timezone, dateStyle: "medium", timeStyle: "short" })} · {detail.recent_contacts[0].body}</p>}
          {detail.recent_error && <div className="followup-details__error"><strong>最近检查错误：</strong>{detail.recent_error[1]}{arrangement.status === "active" && <button type="button" disabled={busy || isEnded} onClick={retryFailed}>{busy && !retrying ? "正在处理…" : "重试最近检查"}</button>}</div>}
          {!isEnded && arrangement.status === "active" && <div className="followup-details__actions">
            <button type="button" disabled={busy} onClick={() => setEditingAgreement((value) => !value)}>{editingAgreement ? "取消修改" : "修改约定"}</button>
            <button type="button" disabled={busy} onClick={stop}>停止跟进</button>
          </div>}
          {!isEnded && arrangement.status === "stopped" && arrangement.stop_reason !== "task_ended" && <button type="button" disabled={busy} onClick={() => setEditingAgreement(true)}>恢复并设置</button>}
        </> : <p>尚未设置主动跟进。</p>}
        {!isEnded && (!arrangement || editingAgreement) && <form className="followup-details__form" onSubmit={saveAgreement}>
          <label>跟进约定<textarea required maxLength={2000} value={agreement} onChange={(event) => setAgreement(event.target.value)} disabled={busy || retrying} /></label>
          <p className="followup-details__hint">约定必须由用户明确授权。若事务没有截止或安排时间，请先在助理对话中补充检查时间。</p>
          <button className="task-primary-action" type="submit" disabled={busy || !agreement.trim()}>{arrangement?.status === "stopped" ? "恢复跟进" : arrangement ? "保存约定" : "开启跟进"}</button>
        </form>}
        {!isEnded && arrangement?.status === "active" && <details className="followup-details__feedback">
          <summary>记录进展</summary>
          <form className="followup-details__form" onSubmit={sendFeedback}>
            <label>反馈类型<select value={report} onChange={(event) => setReport(event.target.value as FollowupFeedbackRequest["report"])} disabled={busy || retrying}>
              <option value="updated">有新进展</option><option value="not_done">尚未完成</option><option value="completed">已完成</option><option value="cancelled">已取消</option>
            </select></label>
            <label>进展<textarea required maxLength={1000} value={summary} onChange={(event) => setSummary(event.target.value)} disabled={busy || retrying} /></label>
            <label>阻碍（可选）<textarea maxLength={1000} value={blocker} onChange={(event) => setBlocker(event.target.value)} disabled={busy || retrying} /></label>
            <button type="submit" disabled={busy || !summary.trim()}>保存进展</button>
          </form>
        </details>}
      </>}
      {retryAction && <button type="button" disabled={busy} onClick={() => void runAction(retryAction)}>{busy ? "正在重试…" : `重试：${retryAction.label}`}</button>}
      {loaded && !detail && !error && !isEnded && <form className="followup-details__form" onSubmit={saveAgreement}>
        <label>跟进约定<textarea required maxLength={2000} value={agreement} onChange={(event) => setAgreement(event.target.value)} disabled={busy || retrying} /></label>
        <p className="followup-details__hint">约定必须由用户明确授权。若事务没有截止或安排时间，请先在助理对话中补充检查时间。</p>
        <button className="task-primary-action" type="submit" disabled={busy || !agreement.trim()}>开启跟进</button>
      </form>}
      {loaded && <button type="button" className="followup-details__refresh" disabled={busy || loading} onClick={() => void reload()}>{loading ? "正在刷新…" : "刷新跟进"}</button>}
    </div>}
  </section>;
}
