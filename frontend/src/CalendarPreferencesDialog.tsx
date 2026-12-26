import { useEffect, useRef, useState } from "react";
import { ApiError, getCalendarPreferences, updateCalendarPreferences } from "./api";
import { Dialog } from "./Dialog";
import type { CalendarPreferences, CalendarWindow } from "./types";

const weekdays = ["一", "二", "三", "四", "五", "六", "日"];
const modes = { allow: "只允许", block: "禁止", prefer: "优先", avoid: "尽量避开" };

export function CalendarPreferencesDialog({ onClose, onSaved }: { onClose: () => void; onSaved: () => void }) {
  const [draft, setDraft] = useState<CalendarPreferences | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [stale, setStale] = useState(false);
  const operation = useRef<{ signature: string; id: string } | null>(null);
  async function load() {
    setBusy(true); setError("");
    try { setDraft(await getCalendarPreferences()); setStale(false); operation.current = null; }
    catch (reason) { setError(reason instanceof Error ? reason.message : "读取可排窗口失败"); }
    finally { setBusy(false); }
  }
  useEffect(() => { void load(); }, []);

  async function save(value: CalendarPreferences) {
    setError("");
    if (value.windows.some((row) => row.start >= row.end)) {
      setError("结束必须晚于开始，跨夜请在 24:00 处分为两天。"); return;
    }
    const signature = JSON.stringify(value);
    if (operation.current?.signature !== signature) operation.current = { signature, id: crypto.randomUUID() };
    setBusy(true);
    try {
      await updateCalendarPreferences(value, operation.current.id);
      onSaved();
    } catch (reason) {
      if (reason instanceof ApiError && reason.status === 409) { setStale(true); setError("可排窗口已变化。重新读取会替换当前草稿。"); }
      else setError(reason instanceof Error ? reason.message : "保存结果未知，请按原内容重试");
    } finally { setBusy(false); }
  }
  function change(index: number, update: Partial<CalendarWindow>) {
    setDraft((current) => current && ({ ...current, windows: current.windows.map((row, i) => i === index ? { ...row, ...update } : row) }));
  }
  return <Dialog title="长期可排窗口" className="calendar-preferences" onClose={() => { if (!busy) onClose(); }}>
    <p>按下列时区每周重复。设定允许窗口后，只在这些时段排入。禁止时段优先，偏好只影响排序。不会更改跟进联系时间。</p>
    {draft && <form className="calendar-form" onSubmit={(event) => { event.preventDefault(); void save(draft); }}>
      <fieldset disabled={busy}>
        <label>窗口时区（IANA）<input required value={draft.timezone} placeholder="Asia/Shanghai" onChange={(event) => setDraft({ ...draft, timezone: event.target.value })} /></label>
        {draft.windows.map((row, i) => <div className="calendar-window" key={i}>
          <select aria-label={`窗口 ${i + 1} 星期`} value={row.weekday} onChange={(event) => change(i, { weekday: Number(event.target.value) })}>
            {weekdays.map((day, index) => <option value={index + 1} key={day}>周{day}</option>)}
          </select>
          <select aria-label={`窗口 ${i + 1} 方式`} value={row.mode} onChange={(event) => change(i, { mode: event.target.value as CalendarWindow["mode"] })}>
            {Object.entries(modes).map(([mode, label]) => <option value={mode} key={mode}>{label}</option>)}
          </select>
          <input required type="time" aria-label={`窗口 ${i + 1} 开始`} value={row.start} onChange={(event) => change(i, { start: event.target.value })} />
          <input required pattern="([01][0-9]|2[0-3]):[0-5][0-9]|24:00" title="HH:mm，可填 24:00" aria-label={`窗口 ${i + 1} 结束`} value={row.end} onChange={(event) => change(i, { end: event.target.value })} />
          <button type="button" aria-label={`删除窗口 ${i + 1}`} onClick={() => setDraft({ ...draft, windows: draft.windows.filter((_, index) => index !== i) })}>删除</button>
        </div>)}
        {!draft.windows.length && <p>使用默认时段 09:00–12:00、14:00–18:00。</p>}
        <small>结束可填 24:00。跨夜请分为两天。</small>
        <div className="calendar-actions">
          <button type="button" onClick={() => setDraft({ ...draft, windows: [...draft.windows, { weekday: 1, start: "09:00", end: "12:00", mode: "allow" }] })}>添加窗口</button>
          <button type="button" onClick={() => setDraft({ ...draft, windows: [] })}>清空并恢复默认</button>
        </div>
        <button type="submit" className="primary-button" disabled={stale}>保存整周设置</button>
      </fieldset>
    </form>}
    {busy && <p role="status">正在处理…</p>}
    {error && <p role="alert">{error}</p>}
    {error && (stale || !draft) && <button type="button" disabled={busy} onClick={() => void load()}>重新读取可排窗口</button>}
  </Dialog>;
}
