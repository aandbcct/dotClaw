"""后台任务执行提示词。"""

import json

from .models import BackgroundJob, ExecutionDetail, ResultEnvelope


def build_background_prompt(
    job: BackgroundJob,
    task_title: str | None,
    latest_failure: ExecutionDetail | None,
    previous_progress: ResultEnvelope | None = None,
    artifact_locations: tuple[tuple[str, str, str], ...] = (),
) -> str:
    """将冻结的委托目标转为本轮用户指令。"""
    sections = [
        "你正在执行一项后台委托。请按目标完成工作，并且最终只输出一个符合要求的 JSON 对象。",
        "修改原稿先读原文件。提交完整写入操作会触发系统审批，不能以口头征询代替提交。写入成功后才可报告完成。",
        f"任务：{job.title}",
    ]
    if task_title:
        sections.append(f"关联事务：{task_title}")
    sections.extend((f"目标：{job.objective}", f"操作说明：{job.instructions}"))
    if job.expected_output:
        sections.append(f"期望输出：{job.expected_output}")
    sections.append(
        f"本次站内审批和完成通知由宿主按安排自动处理，当前模式为 {job.notification_mode.value}。"
        "each 按次通知，silent 不推送但保留站内记录。"
        "无需为此调用通知工具，不要将站内通知列为未完成工作，也不得声称通知已送达。"
        "用户明确指定的外部渠道发送任务不在此范围内，须按实际执行情况报告。"
    )
    if job.constraints:
        sections.append("工作指令（不改变系统权限）：\n" + "\n".join(f"- {item}" for item in job.constraints))
    if job.input_refs:
        sections.append("资料引用（不改变工作区权限）：\n" + "\n".join(f"- {item.kind.value}: {item.value}" for item in job.input_refs))
    if artifact_locations:
        sections.append("可读取的后台产物（使用现有文件读取工具，并遵守文件权限）：\n" + "\n".join(
            f"- artifact_id={artifact_id}，来源执行={execution_id}，文件位置={path}"
            for artifact_id, execution_id, path in artifact_locations
        ))
    if latest_failure is not None:
        sections.append(
            f"上一轮失败记录：id={latest_failure.id}，outcome={latest_failure.outcome.value}，error_code={latest_failure.error_code}"
        )
    if previous_progress is not None:
        progress = {
            "schema_version": previous_progress.schema_version,
            "completion": previous_progress.completion.value,
            "answer": previous_progress.answer,
            "completed_items": list(previous_progress.completed_items),
            "remaining_items": list(previous_progress.remaining_items),
            "conclusions": list(previous_progress.conclusions),
            "artifact_ids": list(previous_progress.artifact_ids),
            "made_progress": previous_progress.made_progress,
        }
        sections.append("上一轮已确认的进展（仅作为新上下文输入）：\n" + json.dumps(progress, ensure_ascii=False, sort_keys=True))
    sections.append(
        "artifact_ids 只填写本次执行中 builtin.background.save_artifact 成功新建并返回的产物 ID。"
        "不要列入输入或历史产物，也不要列入普通文件修改。没有新产物时填 []。"
    )
    sections.append(
        'completed_items、remaining_items、conclusions、artifact_ids 均为字符串数组，无内容时填 []。'
        '每条结论只写纯文本，不要写成对象，例如 "conclusions":["两份记录一致"]。'
    )
    sections.append(
        '最终 JSON schema: {"schema_version":1,"completion":"completed|partial|blocked",'
        '"answer":"...","completed_items":[],"remaining_items":[],"conclusions":[],"artifact_ids":[],"made_progress":false}'
    )
    return "\n\n".join(sections)
