import { DateTime } from "luxon";
import type { TimeDraft } from "./calendarTime";
import { possibleTimes } from "./reminderTime";

export function CalendarTimeFields({ label, dateLabel, timeLabel, timezone, value, onChange, dateOnly = false, disabled, required = true }: {
  label: string; dateLabel: string; timeLabel: string; timezone: string; value: TimeDraft; onChange: (value: TimeDraft) => void;
  dateOnly?: boolean; disabled?: boolean; required?: boolean;
}) {
  const choices = dateOnly ? [] : possibleTimes(value.date, value.time, timezone);
  const selected = value.instant && DateTime.fromISO(value.instant, { zone: timezone });
  return <div className="calendar-time-fields" role="group" aria-label={label + "输入"}>
    <span>{label}</span>
    <span className="reminder-date-fields">
      <input aria-label={dateLabel} disabled={disabled} required={required} type="date" value={value.date}
        onChange={(event) => onChange({ ...value, date: event.target.value, instant: "" })} />
      {!dateOnly && <input aria-label={timeLabel} disabled={disabled} required={required} type="time" value={value.time}
        onChange={(event) => onChange({ ...value, time: event.target.value, instant: "" })} />}
    </span>
    {choices.length > 1 && <label>{timeLabel}的 UTC 偏移
      <select disabled={disabled} required value={selected ? selected.toFormat("ZZ") : ""} onChange={(event) => {
        const match = choices.find((choice) => choice.toFormat("ZZ") === event.target.value);
        onChange({ ...value, instant: match ? match.toISO()! : "" });
      }}>
        <option value="">当地时刻重复，请选择</option>
        {choices.map((choice) => <option key={choice.offset} value={choice.toFormat("ZZ")}>UTC{choice.toFormat("ZZ")}</option>)}
      </select>
    </label>}
    {!dateOnly && selected && (selected.second !== 0 || /\.\d*[1-9]/.test(value.instant)) && <small>保留原时刻 {value.instant}</small>}
  </div>;
}
