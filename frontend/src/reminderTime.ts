import { DateTime } from "luxon";

export function dateTimeInputValue(value: string, timezone: string): { date: string; time: string } {
  const local = DateTime.fromISO(value, { zone: timezone });
  return { date: local.toISODate()!, time: local.toFormat("HH:mm") };
}

export function addDaysToDateInput(date: string, days: number): string {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(date);
  if (!match) throw new Error("请选择有效的日期");
  const shifted = new Date(Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3]) + days));
  return `${String(shifted.getUTCFullYear()).padStart(4, "0")}-${String(shifted.getUTCMonth() + 1).padStart(2, "0")}-${String(shifted.getUTCDate()).padStart(2, "0")}`;
}

export function possibleTimes(date: string, time: string, timezone: string) {
  if (!date || !time) return [];
  const local = DateTime.fromISO(date + "T" + time, { zone: timezone });
  if (!local.isValid || local.toFormat("yyyy-MM-dd HH:mm") !== date + " " + time.slice(0, 5)) return [];
  return local.getPossibleOffsets().sort((a, b) => a.toMillis() - b.toMillis());
}

export function dateTimeToRfc3339(date: string, time: string, timezone: string): string {
  if (!date || !time) throw new Error("请选择日期和时刻");
  const choices = possibleTimes(date, time, timezone);
  if (!choices.length) throw new Error("该日期和时间在应用时区中不存在，请选择其他时间");
  if (choices.length !== 1) throw new Error("当地时刻重复，请选择 UTC 偏移");
  return choices[0].toUTC().toISO()!;
}
