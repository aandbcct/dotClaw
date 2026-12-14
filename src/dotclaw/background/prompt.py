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
        "仅调用当前提供的工具。缺少工具时，用 builtin.tools.discover 按名称或描述查找，"
        "再用 builtin.tools.load 提交完整名称列表；已知名称可直接加载。"
        "不要在同一条模型响应中加载并调用新工具。收到 loaded 或 already_loaded 回执后，"
        "直接调用当前已提供定义的工具继续任务，不等待用户再发消息，不用最终答复代替调用。"
        "加载不会执行操作或扩大权限。所需工具不可用时如实报告阻碍。",
        "修改已有原稿时，必须在本次运行中先用 builtin.files.read_text 读取原稿。"
        "若尚无写工具定义，用 builtin.tools.load 加载 builtin.files.write_text，收到回执且已有定义后直接调用。"
        "调用 builtin.files.write_text(path, content) 提交原路径和拟写入的完整内容，系统会自动挂起等待审批，"
        "无需查找独立审批工具。不得把自然语言当作批准，不得绕过拒绝，只有收到写入成功回执才能报告修改完成。",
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
