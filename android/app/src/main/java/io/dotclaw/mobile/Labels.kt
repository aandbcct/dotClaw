package io.dotclaw.mobile

import com.google.gson.JsonElement
import com.google.gson.JsonObject
import java.time.OffsetDateTime
import java.time.ZoneId
import java.time.format.DateTimeFormatter

private val timeFormat = DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm")

internal fun stamp(value: String?, timezone: String? = null): String {
    if (value == null) return "暂无"
    if (!value.contains('T')) return value
    val zone = timezone?.let { ZoneId.of(it) } ?: ZoneId.systemDefault()
    return timeFormat.format(OffsetDateTime.parse(value).atZoneSameInstant(zone))
}

internal fun label(value: String?) = when (value) {
    null -> "等待核对"
    "in_progress", "running", "dispatched" -> "执行中"
    "pending" -> "待办"
    "completed", "succeeded", "finished" -> "已完成"
    "unchanged" -> "未更改"
    "cancelled" -> "已取消"
    "ended" -> "已结束"
    "settled" -> "已结算"
    "rescheduled" -> "已重新安排"
    "partial", "partially_succeeded" -> "部分成功"
    "failed" -> "失败"
    "abandoned" -> "已放弃"
    "interrupted" -> "已中断"
    "expired" -> "已过期"
    "superseded" -> "已被取代"
    "queued" -> "排队中"
    "preparing" -> "准备中"
    "recoverable" -> "可恢复，请到电脑处理"
    "waiting_delegation" -> "等待委派结果"
    "waiting_approval" -> "等待审批"
    "cancelling" -> "正在停止"
    "active" -> "生效中"
    "paused" -> "已暂停"
    "fired" -> "已触发"
    "missed" -> "已错过"
    "archived" -> "已归档"
    "stopped" -> "已停止"
    "needs_attention" -> "需要处理"
    "reminder" -> "提醒"
    "followup" -> "主动汇报"
    "recovery_summary" -> "恢复汇总"
    "background" -> "后台工作"
    "correction" -> "更正"
    "update" -> "更新"
    "update_task", "tasks.update" -> "修改事务"
    "change_status", "tasks.status" -> "变更事务状态"
    "update_reminder", "reminders.update" -> "修改提醒"
    "change_reminder_status", "reminders.status" -> "变更提醒状态"
    "tasks.create" -> "创建事务"
    "reminders.create" -> "设置提醒"
    "batch.apply" -> "应用批量操作"
    "batch.prepare" -> "准备批量提案"
    "pause" -> "暂停"
    "resume" -> "恢复"
    "cancel" -> "取消"
    "task_ended" -> "事务已结束"
    "invalid_local_time" -> "提醒时间在当地时区无效"
    "event_moved_past" -> "事件提醒时间已过"
    "deadline_moved_past" -> "截止提醒时间已过"
    "event_time_removed_or_changed_kind" -> "事件时间已移除或类型已变更"
    "deadline_removed_or_changed_kind" -> "截止时间已移除或类型已变更"
    else -> value
}

internal fun ruleText(rule: JsonObject, zone: String): String {
    val time = rule.text("local_time")
    return when (rule.required("kind")) {
        "at" -> stamp(rule.required("at"), zone)
        "before_deadline" -> "截止前 ${rule.number("offset_minutes")} 分钟"
        "before_event" -> "事件前 ${rule.number("offset_minutes")} 分钟"
        "before_date" -> "提前 ${rule.number("days_before")} 天 $time"
        "daily" -> "每天 $time"
        "weekly" -> "每周" + rule.getAsJsonArray("weekdays").joinToString("、") { "一二三四五六日"[it.asInt].toString() } + " $time"
        "monthly" -> "每月 ${rule.number("day")} 日 $time"
        "yearly" -> "每年 ${rule.number("month")} 月 ${rule.number("day")} 日 $time"
        else -> fields(rule)
    }
}

private val fieldNames = mapOf(
    "title" to "标题", "description" to "说明", "status" to "状态", "deadline" to "截止",
    "next_fire_at" to "下次提醒", "version" to "版本", "action" to "操作", "id" to "编号",
    "task_id" to "事务编号", "reminder_id" to "提醒编号", "kind" to "类型", "value" to "值",
    "expected_version" to "预期版本", "expected_task_version" to "事务版本", "planning" to "计划",
    "event_time" to "事件时间", "scheduled_time" to "安排时间", "time_text" to "时间说明",
    "related_task_id" to "关联事务", "patch" to "变更", "rule" to "规则", "reminder_rule" to "提醒规则",
    "reminder_summary" to "提醒摘要", "at" to "时刻", "local_time" to "当地时间",
    "days_before" to "提前天数", "offset_minutes" to "提前分钟数", "weekdays" to "星期（从周一 0 开始）",
    "month" to "月", "day" to "日",
)

// 完整遍历提案字段，保留嵌套层次、空值及未知键，避免摘要掩盖其他变更。
internal fun fields(value: JsonElement, depth: Int = 0): String = when {
    value.isJsonObject -> value.asJsonObject.entrySet().joinToString("\n") { (key, item) ->
        "  ".repeat(depth) + (fieldNames[key] ?: key) + "  " + when {
            item.isJsonObject -> "\n" + fields(item, depth + 1)
            key in setOf("status", "action") && item.isJsonPrimitive -> label(item.asString)
            else -> fields(item, depth + 1)
        }
    }.ifEmpty { "无字段" }
    value.isJsonArray -> value.asJsonArray.joinToString("、", "[", "]") { fields(it, depth) }
    value.isJsonNull -> "未设置"
    else -> value.asString.ifEmpty { "空文本" }
}
