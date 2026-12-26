import { useEffect, useState, type ReactNode } from "react";
import { searchSessions } from "./api";
import { Dialog } from "./Dialog";
import type { SearchHit, SearchResults } from "./types";

/** 防抖与取消共同隔离过期搜索响应，原文只作为文本呈现。 */
export function SearchDialog({ onClose, onSelect, actions }: {
  onClose: () => void; onSelect: (hit: SearchHit) => void;
  actions?: { title: string; icon: ReactNode; select: () => void; recent?: boolean }[];
}) {
  const [index, setIndex] = useState(0);
  const [query, setQuery] = useState("");
  const [result, setResult] = useState<SearchResults | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  useEffect(() => {
    let active = true;
    const controller = new AbortController();
    setResult(null); setError(""); setLoading(Boolean(query.trim()));
    const timer = window.setTimeout(async () => {
      if (!query.trim()) return;
      try {
        const value = await searchSessions(query.trim(), controller.signal);
        if (active) setResult(value);
      } catch (caught) {
        if (active) setError(caught instanceof Error ? caught.message : "搜索失败");
      } finally { if (active) setLoading(false); }
    }, 250);
    return () => { active = false; controller.abort(); window.clearTimeout(timer); };
  }, [query]);
  const options = actions?.filter((action) => !query.trim() || (!action.recent && action.title.includes(query.trim()))) ?? [];
  const count = options.length + (result?.items.length ?? 0);
  const selected = Math.min(index, count - 1);
  useEffect(() => {
    if (actions) document.getElementById("quick-" + selected)?.scrollIntoView?.({ block: "nearest" });
  }, [selected]);
  return <Dialog title={actions ? "搜索与跳转" : "搜索对话"} className="search-dialog" onClose={onClose}>
    <input data-initial-focus autoFocus type="search" maxLength={100} aria-label="搜索历史正文"
      placeholder={actions ? "搜索页面、对话和归档正文…" : "搜索标题、问题和回答…"} value={query}
      onChange={(event) => { setIndex(0); setResult(null); setQuery(event.target.value); }}
      onKeyDown={(event) => {
        if (!actions || !count || event.nativeEvent.isComposing) return;
        if (event.key === "ArrowDown" || event.key === "ArrowUp") {
          event.preventDefault();
          setIndex((selected + count + (event.key === "ArrowDown" ? 1 : -1)) % count);
        } else if (event.key === "Enter") {
          event.preventDefault();
          if (selected < options.length) options[selected].select();
          else if (result) onSelect(result.items[selected - options.length]);
        }
      }} />
    <div className="search-results" aria-live="polite">
      {options.map((action, i) => <button key={i} type="button" id={"quick-" + i} className="desk-jump"
        aria-current={selected === i} onClick={action.select}>
        {action.icon}<span>{action.title}</span><small>{action.recent ? "最近对话" : "工作区"}</small>
      </button>)}
      {!actions && !query.trim() && <p className="muted empty-note">输入关键词，搜索全部对话与归档记录</p>}
      {loading && <p className="muted empty-note">正在搜索…</p>}
      {error && <p className="inline-error" role="alert">{error}</p>}
      {result?.items.length === 0 && !options.length && <p className="muted empty-note">没有找到匹配的对话</p>}
      {result?.items.map((hit, index) => <button type="button" id={actions ? "quick-" + (options.length + index) : undefined} aria-current={actions ? selected === options.length + index : undefined} key={`${hit.session_id}-${hit.message_id}-${index}`} onClick={() => onSelect(hit)}><strong>{hit.title}</strong>{hit.archived && <span className="tag">已归档</span>}<p>{hit.snippet}</p></button>)}
      {result?.has_more && <p className="muted">还有更多结果，请缩小关键词范围。</p>}
    </div>
  </Dialog>;
}
