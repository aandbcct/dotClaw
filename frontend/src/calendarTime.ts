import { DateTime } from "luxon";
import { dateTimeToRfc3339 } from "./reminderTime";
import type { CalendarInterval, PersonalTaskPlanning, TaskDeadline } from "./types";

export function plannedStart(planning: PersonalTaskPlanning) {
  return planning.kind === "event" ? planning.event_time : planning.scheduled_time;
}

export function showTime(value: string, zone?: string): string {
  if (!value.includes("T")) return value;
  const local = DateTime.fromISO(value, { setZone: true, zone });
  const shown = zone ? local.setZone(zone) : local;
  const fraction = value.match(/\.\d+/)?.[0] || "";
  return shown.toFormat("yyyy-MM-dd HH:mm") + (shown.second || Number(fraction) ? shown.toFormat(":ss") + fraction : "") + " " + shown.toFormat("ZZ");
}

export function showInterval({ start, end }: CalendarInterval, zone?: string): string {
  const left = showTime(start, zone), right = showTime(end, zone);
  if (!start.includes("T")) return left + " 至 " + right + "（不含结束日）";
  return left + " 至 " + (left.slice(0, 10) === right.slice(0, 10) ? right.slice(11) : right);
}

export function timeDraft(value: TaskDeadline | null | undefined, timezone: string, verifyWallTime = false) {
  // 拖选格子时，网格为回拨或跳时自动填入的偏移并非用户的选择。
  if (verifyWallTime && value?.kind === "datetime") return { date: value.value.slice(0, 10), time: value.value.slice(11, 16), instant: "" };
  const local = value?.kind === "datetime" ? DateTime.fromISO(value.value, { zone: timezone }) : null;
  return {
    date: local?.toISODate() || value?.value || "",
    time: local?.toFormat("HH:mm") || "09:00",
    instant: local ? value!.value : "",
  };
}
export type TimeDraft = ReturnType<typeof timeDraft>;

export function draftTime({ date, time, instant }: TimeDraft, timezone: string): string {
  // 旧值含秒、小数及回拨偏移，未编辑时直接沿用原串。
  return instant || dateTimeToRfc3339(date, time, timezone);
}

// 服务端时刻精确到微秒。平移保留实际经过的时间，全天则按当地日数平移。
function micros(value: string) {
  const fraction = (value.match(/\.(\d+)/)?.[1] || "").padEnd(6, "0");
  return BigInt(Date.parse(value)) * 1000n + BigInt(fraction.slice(3, 6));
}
export function elapsedMicros({ start, end }: CalendarInterval) {
  return micros(end) - micros(start);
}
export function showDuration(interval: CalendarInterval) {
  const duration = elapsedMicros(interval);
  const minutes = duration / 60_000_000n, seconds = Number(duration % 60_000_000n) / 1_000_000;
  return [minutes ? minutes + " 分钟" : "", seconds ? seconds + " 秒" : ""].filter(Boolean).join(" ");
}
export function shiftEnd(start: TaskDeadline, end: TaskDeadline, next: TaskDeadline): TaskDeadline {
  if (start.kind === "date") {
    const days = DateTime.fromISO(end.value, { zone: "utc" }).diff(DateTime.fromISO(start.value, { zone: "utc" }), "days").days;
    return { kind: "date", value: DateTime.fromISO(next.value, { zone: "utc" }).plus({ days }).toISODate()! };
  }
  return addMicros(next.value, elapsedMicros({ start: start.value, end: end.value }));
}
export function addMicros(start: string, duration: bigint): TaskDeadline {
  const timestamp = micros(start) + duration;
  const rest = (timestamp % 1000n + 1000n) % 1000n;
  const iso = new Date(Number((timestamp - rest) / 1000n)).toISOString();
  return { kind: "datetime", value: rest ? iso.replace("Z", String(rest).padStart(3, "0") + "Z") : iso };
}
export function validOrder(start: TaskDeadline, end: TaskDeadline) {
  return start.kind === "date" ? start.value < end.value : micros(start.value) < micros(end.value);
}
