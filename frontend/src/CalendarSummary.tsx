import { showInterval, showTime } from "./calendarTime";
import type { CalendarCoverage, CalendarSelection, CalendarItem, CalendarSlots } from "./types";

export type ItemActions = { onOpen: (id: string) => void; onSelect: (interval: CalendarSelection) => void };

export function Coverage({ sources, timezone }: { sources: CalendarCoverage[]; timezone: string }) {
  const status = { complete: "已核对", partial: "覆盖不完整", unavailable: "无法核对", denied: "无权读取" };
  if (!sources.length) return <p className="calendar-warning">未提供覆盖范围，无法确认空闲。</p>;
  return <details className="calendar-coverage">
    <summary>
      {sources.length === 1 && sources[0].source === "local" && "仅本地日程，外部未核对。"}
      {sources.map((source, index) => <span key={index} className={source.status === "complete" ? "" : "calendar-warning"}>
        {source.source === "local" ? "本地" : source.source} · {status[source.status]}
      </span>)}
    </summary>
    {sources.map((source, index) => <p key={index}>{source.source === "local" ? "本地" : source.source} · {showInterval({ start: source.from, end: source.until }, timezone)} · 快照 {showTime(source.as_of, timezone)}</p>)}
  </details>;
}

export function calendarItemState(item: CalendarItem) {
  return [item.estimated && "估时", !item.busy && "不占用", item.status === "completed" && "已完成", item.status === "cancelled" && "已取消"].filter(Boolean).join(" · ");
}

export function CalendarNotes({ items, title, timezone, onOpen }: { items: CalendarItem[]; title: string; timezone: string; onOpen: ItemActions["onOpen"] }) {
  if (!items.length) return null;
  return <section className="calendar-notes" aria-label={title}>
    <strong>{title}</strong>
    {items.map((item, index) => {
      const time = title === "截止" ? item.deadline : item.start;
      return <button key={index} type="button" onClick={() => onOpen(item.task_id)}>
        {item.title} · {time && (item.end && title !== "截止" ? showInterval({ start: time.value, end: item.end.value }, timezone) : showTime(time.value, timezone))} {item.reason || (!item.end && time === item.start ? time?.kind === "date" ? "时间待定" : "结束未知" : "")} {calendarItemState(item)}
      </button>;
    })}
  </section>;
}

export function SlotResults({ slots, onOpen, onSelect }: { slots: CalendarSlots; onOpen: ItemActions["onOpen"]; onSelect?: ItemActions["onSelect"] }) {
  const complete = slots.coverage.length > 0 && slots.coverage.every((source) => source.status === "complete");
  return <section aria-label="忙闲结果">
    <Coverage sources={slots.coverage} timezone={slots.timezone} />
    <CalendarNotes items={slots.uncertain} title="时间待核对" timezone={slots.timezone} onOpen={onOpen} />
    {slots.busy.map((interval, index) => <p key={index}>已占用 · {showInterval(interval, slots.timezone)}</p>)}
    {complete ? <>
      {slots.free.length ? slots.free.map((interval, index) => <p key={index}>空档 · {showInterval(interval, slots.timezone)}</p>) : <p>没有可用空档。</p>}
      {slots.candidates.map((slot, index) => <div className="calendar-card" key={index}>
        <strong>推荐 {index + 1} · {showInterval(slot, slots.timezone)}</strong>
        {slot.reasons.map((reason, i) => <p key={i}>{reason}</p>)}
        {onSelect && <button type="button" onClick={() => onSelect(slot)}>用这个时段新建</button>}
      </div>)}
    </> : <p>覆盖不完整，不能确定空闲或推荐安排。</p>}
    {slots.reasons.map((reason, index) => <p key={index}>{reason}</p>)}
  </section>;
}
