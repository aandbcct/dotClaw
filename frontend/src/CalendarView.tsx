import { useEffect, useMemo, useState } from "react";
import { DateTime } from "luxon";
import FullCalendar from "@fullcalendar/react";
import timeGridPlugin from "@fullcalendar/timegrid";
import interactionPlugin from "@fullcalendar/interaction";
import luxonPlugin from "@fullcalendar/luxon3";
import zhCn from "@fullcalendar/core/locales/zh-cn";
import { getCalendar, getCalendarSlots } from "./api";
import { CalendarTimeFields } from "./CalendarTimeFields";
import { CalendarNotes, Coverage, SlotResults, calendarItemState, type ItemActions } from "./CalendarSummary";
import { draftTime, showInterval, timeDraft } from "./calendarTime";
import { Dialog } from "./Dialog";
import { possibleTimes } from "./reminderTime";
import type { CalendarItem, CalendarRange, CalendarSearch, CalendarSlots } from "./types";
import "./calendar.css";

const plugins = [timeGridPlugin, interactionPlugin, luxonPlugin];

function FreeBusy({ timezone, from, until, onOpen, onSelect, onClose }: ItemActions & { timezone: string; from: string; until: string; onClose: () => void }) {
  const [start, setStart] = useState(() => timeDraft({ kind: "datetime", value: from }, timezone));
  const [end, setEnd] = useState(() => timeDraft({ kind: "datetime", value: until }, timezone));
  const [duration, setDuration] = useState("");
  const [result, setResult] = useState<{ slots: CalendarSlots; constraints: CalendarSearch } | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  async function query() {
    setLoading(true); setError(""); setResult(null);
    try {
      const lower = draftTime(start, timezone), upper = draftTime(end, timezone);
      if (Date.parse(lower) >= Date.parse(upper)) throw new Error("请选择非空时间范围");
      const limit = DateTime.fromISO(lower, { zone: timezone }).startOf("day").plus({ days: 31 });
      if (Date.parse(upper) > limit.toMillis()) throw new Error("单次最多查询 31 个当地日");
      const constraints = { from: lower, until: upper, duration_minutes: duration ? Number(duration) : undefined };
      setResult({ slots: await getCalendarSlots(lower, upper, constraints.duration_minutes), constraints });
    } catch (reason) { setError(reason instanceof Error ? reason.message : "查询忙闲失败"); }
    finally { setLoading(false); }
  }
  return <Dialog title="查找空闲时间" onClose={onClose}>
    <form className="calendar-form" onSubmit={(event) => { event.preventDefault(); void query(); }} onChange={() => { setResult(null); setError(""); }}>
      <small>{timezone} · 最多 31 个当地日</small>
      <CalendarTimeFields label="开始" dateLabel="查询开始日期" timeLabel="查询开始时刻" timezone={timezone} value={start} onChange={setStart} disabled={loading} />
      <CalendarTimeFields label="结束（不含）" dateLabel="查询结束日期" timeLabel="查询结束时刻" timezone={timezone} value={end} onChange={setEnd} disabled={loading} />
      <label>所需分钟数（留空仅查空档）<input type="number" min="1" step="1" disabled={loading} value={duration} onChange={(event) => setDuration(event.target.value)} /></label>
      <button type="submit" disabled={loading} className="primary-button">{loading ? "正在查询…" : "查询空闲"}</button>
    </form>
    {error && <p role="alert">{error}</p>}
    {result && <SlotResults slots={result.slots} onOpen={(id) => { onClose(); onOpen(id); }}
      onSelect={(slot) => { onClose(); onSelect({ ...slot, constraints: result.constraints }); }} />}
  </Dialog>;
}

function gridEvents(items: CalendarItem[], timezone: string) {
  const complete = items.filter((item) => item.start && item.end);
  const occupied = complete.filter((item) => item.busy && ["pending", "in_progress"].includes(item.status)).map((item) => ({
    id: item.task_id, start: DateTime.fromISO(item.start!.value, { zone: timezone }).toMillis(), end: DateTime.fromISO(item.end!.value, { zone: timezone }).toMillis(),
  })).sort((a, b) => a.start - b.start);
  const overlapping = new Set<string>();
  let latest: typeof occupied[number] | undefined;
  for (const item of occupied) {
    if (latest && item.start < latest.end) { overlapping.add(item.id); overlapping.add(latest.id); }
    if (!latest || latest.end < item.end) latest = item;
  }
  return complete.map((item) => {
    const overlap = overlapping.has(item.task_id);
    const ended = ["completed", "cancelled"].includes(item.status);
    return {
      id: item.task_id, start: item.start!.value, end: item.end!.value, allDay: item.start!.kind === "date",
      title: [overlap && "重叠", calendarItemState(item), item.title].filter(Boolean).join(" · "),
      classNames: [overlap ? "calendar-overlap" : ended || !item.busy ? "calendar-transparent" : "calendar-busy"],
      extendedProps: { description: showInterval({ start: item.start!.value, end: item.end!.value }, timezone) },
    };
  });
}

export function CalendarView({ timezone, view, revision, date, onDate, onOpen, onSelect }: ItemActions & {
  timezone: string; view: "week" | "day"; revision: number; date: string; onDate: (date: string) => void;
}) {
  const anchor = date ? DateTime.fromISO(date, { zone: timezone }) : DateTime.now().setZone(timezone);
  const first = anchor.startOf(view);
  const days = view === "week" ? 7 : 1;
  const from = first.toISO()!, until = first.plus({ days }).toISO()!;
  const [includeEnded, setIncludeEnded] = useState(false);
  const [freeBusy, setFreeBusy] = useState(false);
  const key = JSON.stringify([from, until, includeEnded]);
  const [range, setRange] = useState<{ key: string; revision: number; value: CalendarRange } | null>(null);
  const snapshot = range?.key === key ? range.value : null;
  const events = useMemo(() => snapshot ? gridEvents(snapshot.items, timezone) : [], [snapshot, timezone]);
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setError("");
    void getCalendar(from, until, includeEnded, controller.signal).then((result) => {
      if (!controller.signal.aborted) setRange({ key, revision, value: result });
    }).catch((reason) => {
      if (!controller.signal.aborted) {
        setRange(null); setError(reason instanceof Error ? reason.message : "无法读取日程");
      }
    });
    return () => controller.abort();
  }, [key, revision, retry]);
  const unit = view === "week" ? "周" : "天";
  return <section aria-label="日历" className="calendar-view">
    <div className="calendar-actions">
      <button type="button" onClick={() => onDate(anchor.minus({ days }).toISODate()!)}>上一{unit}</button>
      <button type="button" onClick={() => onDate("")}>今天</button>
      <button type="button" onClick={() => onDate(anchor.plus({ days }).toISODate()!)}>下一{unit}</button>
      <input aria-label="定位日期" type="date" value={anchor.toISODate()!} onChange={(event) => onDate(event.target.value)} />
      <label><input type="checkbox" checked={includeEnded} onChange={(event) => setIncludeEnded(event.target.checked)} />显示已结束</label>
      <button type="button" className="primary-button" onClick={() => setFreeBusy(true)}>查空闲</button>
    </div>
    {error ? <p role="alert">日历读取失败 · {error} <button onClick={() => setRetry((n) => n + 1)}>重试读取日历</button></p>
      : !snapshot ? <p role="status">正在读取日程…</p> : <>
        {range?.revision !== revision && <p role="status">正在刷新日程…</p>}
        <Coverage sources={snapshot.coverage} timezone={timezone} />
        <CalendarNotes title="截止" items={snapshot.deadlines} timezone={timezone} onOpen={onOpen} />
        <CalendarNotes title="安排提示" items={snapshot.items.filter((item) => item.reason)} timezone={timezone} onOpen={onOpen} />
        <CalendarNotes title="时间待核对" items={snapshot.uncertain} timezone={timezone} onOpen={onOpen} />
        <CalendarNotes title="待补时间" items={snapshot.items.filter((item) => !item.end && !snapshot.uncertain.some((risk) => risk.task_id === item.task_id))} timezone={timezone} onOpen={onOpen} />
        <p className="calendar-help">拖选空白时段新建，点选日程编辑。触屏可长按拖选。</p>
        <div className={view === "week" ? "calendar-grid calendar-grid--week" : "calendar-grid"} inert={range?.revision !== revision}>
          <FullCalendar key={view + from} plugins={plugins} initialView={view === "week" ? "timeGridWeek" : "timeGridDay"}
            initialDate={first.toISODate()!} timeZone={timezone} locale={zhCn} firstDay={1} nowIndicator
            headerToolbar={false} height="var(--calendar-height, min(70vh, 760px))" scrollTime="07:00:00" allDayText="全天"
            selectable editable={false} selectMirror slotEventOverlap={false} eventInteractive
            events={events}
            eventClick={({ event }) => onOpen(event.id)}
            eventDidMount={({ el, event }) => { el.title = event.title + " · " + event.extendedProps.description; }}
            select={({ startStr, endStr, allDay, view: grid }) => {
              grid.calendar.unselect();
              const verifyWallTime = !allDay && [startStr, endStr].some((value) =>
                possibleTimes(value.slice(0, 10), value.slice(11, 16), timezone).length !== 1);
              onSelect({ start: startStr, end: endStr, verifyWallTime });
            }} />
        </div>
      </>}
    {freeBusy && <FreeBusy timezone={timezone} from={from} until={until} onClose={() => setFreeBusy(false)} onOpen={onOpen} onSelect={onSelect} />}
  </section>;
}
