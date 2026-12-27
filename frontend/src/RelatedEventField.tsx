import { useEffect, useState } from "react";
import { ApiError, getPersonalTask, listPersonalTasks } from "./api";
import type { PersonalTask } from "./types";

export function RelatedEventField({ taskId, id, onChange, disabled }: {
  taskId?: string; id: string | null; onChange: (id: string | null) => void; disabled: boolean;
}) {
  const [title, setTitle] = useState("");
  const [error, setError] = useState("");
  const [searching, setSearching] = useState(false);
  const [keyword, setKeyword] = useState("");
  const [options, setOptions] = useState<PersonalTask[]>([]);
  const [loading, setLoading] = useState(false);
  const [searched, setSearched] = useState(false);

  useEffect(() => {
    setTitle(""); setError("");
    if (!id) return;
    let active = true;
    void getPersonalTask(id).then((task) => {
      if (!active) return;
      if (task.planning?.kind !== "event" || ["completed", "cancelled"].includes(task.status)) setError("关联事件已失效");
      else setTitle(task.title);
    }).catch((reason) => {
      if (active) setError(reason instanceof ApiError && reason.status === 404 ? "关联事件已失效" : "无法读取关联事件，请重试。");
    });
    return () => { active = false; };
  }, [id]);

  async function search() {
    setLoading(true); setSearched(false); setOptions([]);
    try {
      const events: PersonalTask[] = [];
      let offset = 0;
      while (true) {
        const page = await listPersonalTasks({ filter: "active", plan_filter: "all", keyword: keyword.trim(), deadline_from: null, deadline_until: null, overdue_only: false, offset, limit: 50 });
        events.push(...page.items.filter((task) => task.id !== taskId && task.planning.kind === "event"));
        if (!page.has_more || !page.items.length) break;
        offset += page.items.length;
      }
      setOptions(events); setSearched(true);
    } catch (reason) { setError(reason instanceof Error ? reason.message : "搜索事件失败"); }
    finally { setLoading(false); }
  }

  return <div className="calendar-relation">
    {id && <><span>已关联事件</span>{title && <strong> · {title}</strong>}
      <button type="button" disabled={disabled} onClick={() => onChange(null)}>解除关联</button></>}
    <button type="button" disabled={disabled} onClick={() => setSearching(!searching)}>{searching ? "收起事件搜索" : id ? "改绑事件" : "关联事件"}</button>
    {error && <p role="status">{error}</p>}
    {searching && <>
      <label>事件关键词<input disabled={disabled || loading} value={keyword} onChange={(event) => setKeyword(event.target.value)} /></label>
      <button type="button" disabled={loading || disabled} onClick={() => void search()}>{loading ? "正在查找…" : "查找事件"}</button>
      {searched && !options.length && <p>没有匹配的未结束事件。</p>}
      {options.map((item) => <button type="button" disabled={disabled} key={item.id} onClick={() => { onChange(item.id); setSearching(false); }}>{item.title} · {item.planning.event_time?.value || "时间待定"}</button>)}
    </>}
  </div>;
}
