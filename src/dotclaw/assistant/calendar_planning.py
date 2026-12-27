"""将原事务动作展开为拟议的最终记录。查询、预览和提交共用同一计算。"""

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
import sqlite3

from .calendar_inputs import CalendarCheckInput, CalendarSubmission, ProposedCreate, ProposedStatus
from .models import (
    AssistantRequestIntent, PlanItem, RequestBatchIntent, RequestCreateIntent, RequestFollowupIntent,
    RequestStatusIntent, RequestUpdateIntent, TaskPatch, TaskPlanningInput, TaskStatusAction, TaskUpdateAction,
)
from .schemas import _parse_task_deadline
from ..personal_tasks.calendar import ACTIVE, check_changes, find_slots, span
from ..personal_tasks.calendar_models import CalendarCheck, CalendarSnapshot, Constraints
from ..personal_tasks.calendar_store import linked_effects
from ..personal_tasks.models import (
    InvalidPersonalTaskInput, PersonalTask, PersonalTaskKind, PersonalTaskStatus, TaskDeadline,
    TaskPlanning, deadline_sort_at, validate_planning_time,
)
from ..personal_tasks.reminder_rules import START_REASONS, next_fire_at
from ..personal_tasks.repository import PersonalTaskNotFound, PersonalTaskVersionConflict


@dataclass
class PreparedCalendar:
    intent: AssistantRequestIntent
    targets: list[PersonalTask]
    check: CalendarCheck
    locked: dict[str, int]
    unplaced: list[str]
    selections: list[str]


def _deadline(value: str | None) -> TaskDeadline | None:
    if value is None:
        return None
    try:
        parsed = _parse_task_deadline(value)
    except ValueError as exc:
        raise InvalidPersonalTaskInput(str(exc)) from exc
    return TaskDeadline("datetime" if isinstance(parsed, datetime) else "date", parsed)


def _existing(tasks: dict[str, PersonalTask], task_id: str, expected: int) -> PersonalTask:
    item = tasks.get(task_id)
    if item is None:
        raise PersonalTaskNotFound(task_id)
    if item.version != expected:
        raise PersonalTaskVersionConflict(task_id)
    return item


def derive_planning(plan: TaskPlanningInput | None, old: TaskPlanning | None,
            rule: Constraints, snapshot: CalendarSnapshot) -> TaskPlanning:
    if plan is None:
        return old or TaskPlanning()
    for item in (plan.event_time, plan.scheduled_time, plan.end_time):
        if item:
            validate_planning_time(item.value, snapshot.timezone)
    if rule.duration_minutes and "end_time" not in plan.model_fields_set:
        start = plan.event_time or plan.scheduled_time
        if start and isinstance(start.value, datetime):
            end = start.value.astimezone(UTC) + timedelta(minutes=rule.duration_minutes)
            plan = plan.model_copy(update={"end_time": start.model_copy(update={"value": end})})
    if (rule.duration_minutes and plan.estimated and plan.kind == "task" and not plan.scheduled_time
            and not plan.end_time):
        # 估计区间要等候选落定以后才构成合法的正式安排。
        plan = plan.model_copy(update={"estimated": False})
    return plan.to_domain(old)


def _target(snapshot: CalendarSnapshot, items: dict[str, PersonalTask], command, key: str,
            rule: Constraints) -> PersonalTask:
    now = snapshot.as_of
    if isinstance(command, (PlanItem, RequestCreateIntent)):
        plan = derive_planning(command.planning, None, rule, snapshot)
        if not command.title or not command.title.strip():
            raise InvalidPersonalTaskInput("请明确要安排的事项")
        return PersonalTask(key, command.title.strip(), command.description or "", PersonalTaskStatus.PENDING,
                            _deadline(command.deadline), now, now, None, 1, plan)
    if isinstance(command, RequestFollowupIntent):
        feedback = command.feedback
        old = _existing(items, command.task_id, feedback.expected_task_version)
        fields = feedback.model_fields_set
        plan = old.planning
        if "scheduled_time" in fields:
            if plan.kind == PersonalTaskKind.EVENT:
                raise InvalidPersonalTaskInput("事件改期请通过事务更新")
            plan = plan.move_scheduled(feedback.scheduled_time)
        deadline = feedback.deadline if "deadline" in fields else old.deadline
        status = (PersonalTaskStatus(feedback.report.value)
                  if feedback.report.value in ("completed", "cancelled") else old.status)
        if (plan, deadline, status) == (old.planning, old.deadline, old.status):
            return old
        return replace(old, version=old.version + 1, planning=plan, deadline=deadline, status=status, updated_at=now)
    old = _existing(items, command.task_id, command.expected_version)
    if isinstance(command, (TaskStatusAction, RequestStatusIntent)):
        return replace(old, status=PersonalTaskStatus(command.status), updated_at=now, version=old.version + 1)
    if not isinstance(command, (TaskUpdateAction, RequestUpdateIntent)):
        raise InvalidPersonalTaskInput("日程组仅支持已有事务的改期或明确取消")
    patch = command.patch
    fields = patch.model_fields_set
    title = patch.title if "title" in fields else old.title
    description = patch.description if "description" in fields else old.description
    if not title or not title.strip() or description is None:
        raise InvalidPersonalTaskInput("标题不能为空且描述不能为 null")
    plan = derive_planning(patch.planning, old.planning, rule, snapshot)
    return replace(old, version=old.version + 1, updated_at=now, title=title.strip(), description=description,
                   deadline=_deadline(patch.deadline) if "deadline" in fields else old.deadline, planning=plan)


def _freeze(command, target: PersonalTask):
    planning = TaskPlanningInput.from_domain(target.planning)
    if isinstance(command, (PlanItem, RequestCreateIntent)):
        return command.model_copy(update={"planning": planning})
    if isinstance(command, (RequestUpdateIntent, TaskUpdateAction)):
        patch = command.patch.model_copy(update={"planning": planning})
        return command.model_copy(update={"patch": patch})
    return command


def _ordered_placements(snapshot: CalendarSnapshot, tasks: list[PersonalTask], rules: dict[str, Constraints],
                        priorities: dict[str, str], estimated: set[str]) -> tuple[list[str], list[str]]:
    """固定项先占用。待选行按优先级、最早截止及原顺序择时，未排项单列。"""
    moving = {task.id for task in tasks}
    fixed = [t for t in snapshot.tasks if t.id not in moving]
    unplaced, selections = [], []
    queue = []
    for index, task in enumerate(tasks):
        rule = rules[task.id]
        if task.status not in (PersonalTaskStatus.PENDING, PersonalTaskStatus.IN_PROGRESS) or task.planning.start or not rule.duration_minutes:
            fixed.append(task)
            continue
        if task.planning.kind == PersonalTaskKind.EVENT:
            raise InvalidPersonalTaskInput("不能为缺少开始时间的事实事件猜测时刻")
        deadline = deadline_sort_at(task.deadline, snapshot.timezone) if task.deadline else None
        if rule.deadline:
            deadline = min(deadline, rule.deadline) if deadline else rule.deadline
        priority = {"high": 0, "normal": 1, "low": 2}[priorities[task.id]]
        queue.append((priority, deadline or datetime.max.replace(tzinfo=UTC), index))
    for _, limit, index in sorted(queue):
        task = tasks[index]
        rule = rules[task.id]
        if limit.year != datetime.max.year:
            rule = rule.model_copy(update={"deadline": limit})
        if task.planning.related_task_id:
            rule = rule.model_copy(update={"related_task_id": task.planning.related_task_id})
        if rule.deadline and rule.deadline <= max(rule.from_ or snapshot.as_of, snapshot.as_of):
            unplaced.append(f"{task.title} 需要连续 {rule.duration_minutes} 分钟，截止时间已过或早于可排范围，请修改期限")
            continue
        result = find_slots(replace(snapshot, tasks=tuple(fixed)), rule, split_days=True)
        if not result.candidates:
            unplaced.append(f"{task.title} 需要连续 {rule.duration_minutes} 分钟，{'，'.join(result.reasons)}")
            continue
        chosen = result.candidates[0]
        plan = replace(task.planning, scheduled_time=TaskDeadline("datetime", chosen.start),
                       end_time=TaskDeadline("datetime", chosen.end), estimated=task.id in estimated)
        tasks[index] = replace(task, planning=plan)
        fixed.append(tasks[index])
        selections.append(f"{task.title}：{'，'.join(chosen.reasons)}")
    return unplaced, selections


def combine_constraints(shared: Constraints, local: Constraints | None, *, reselect: bool = False) -> Constraints:
    if not local or shared == local:
        return shared
    if reselect and shared.duration_minutes and local.duration_minutes not in (None, shared.duration_minutes):
        raise InvalidPersonalTaskInput("改选须保持原时长，如需改变请另行安排")
    # 行内硬限制与整组取交集，空数组或省略字段不能扩大委托范围。
    start = max((v for v in (shared.from_, local.from_) if v is not None), default=None)
    end = min((v for v in (shared.until, local.until) if v is not None), default=None)
    deadline = min((v for v in (shared.deadline, local.deadline) if v is not None), default=None)
    if start and end and start >= end:
        raise InvalidPersonalTaskInput("事项与整组可排范围没有交集")
    windows = local.windows or shared.windows
    if local.windows and shared.windows:
        windows = [i for a in local.windows for b in shared.windows if (i := a.intersect(b))]
        if not windows:
            raise InvalidPersonalTaskInput("事项与整组指定窗口没有交集")
    if shared.related_task_id and local.related_task_id and shared.related_task_id != local.related_task_id:
        raise InvalidPersonalTaskInput("事项与整组的关联事件不一致")
    return Constraints(from_=start, until=end, deadline=deadline, windows=windows,
        duration_minutes=local.duration_minutes or shared.duration_minutes,
        prefer=[*shared.prefer, *local.prefer], avoid=[*shared.avoid, *local.avoid],
        related_task_id=local.related_task_id or shared.related_task_id,
        sources=list(dict.fromkeys([*shared.sources, *local.sources])))


def _evaluate(snapshot: CalendarSnapshot, commands, keys: list[str], shared: Constraints,
              locks: list[str]) -> tuple[list[PersonalTask], CalendarCheck, dict[str, int], list[str], list[str]]:
    items = {task.id: task for task in snapshot.tasks}
    if len(set(keys)) != len(keys):
        raise InvalidPersonalTaskInput("不能重复使用行号或目标")
    locked = {}
    for key in locks:
        if key not in items:
            raise PersonalTaskNotFound(key)
        if key in keys:
            raise InvalidPersonalTaskInput("锁定事项不能同时列为待改目标")
        locked[key] = items[key].version
    rules = {key: combine_constraints(shared, getattr(command, "constraints", None))
             for key, command in zip(keys, commands, strict=True)}
    priorities = {key: getattr(command, "priority", "normal") for key, command in zip(keys, commands, strict=True)}
    tasks = [_target(snapshot, items, cmd, key, rules[key]) for key, cmd in zip(keys, commands, strict=True)]
    estimated = {key for key, cmd in zip(keys, commands, strict=True)
                 if isinstance(cmd, (RequestCreateIntent, PlanItem)) and cmd.planning and cmd.planning.estimated}
    unplaced, selections = _ordered_placements(snapshot, tasks, rules, priorities, estimated)
    check = check_changes(snapshot, tasks, per_task=rules)
    check.impacts.extend(selections)
    for key in locked:
        task = items[key]
        interval = span(task.planning, snapshot.timezone)
        when = "时间待补"
        if interval:
            start = interval.start.astimezone(snapshot.timezone)
            end = interval.end.astimezone(snapshot.timezone)
            when = f"{start.isoformat()} 至 {end.isoformat()}"
        check.impacts.append(f"锁定“{task.title}”，保持原位（{when}）")
    return tasks, check, locked, unplaced, selections


def prepare(snapshot: CalendarSnapshot, submission: CalendarSubmission, allocated_ids: list[str],
            db: sqlite3.Connection | None = None) -> PreparedCalendar:
    intent = submission.intent
    if submission.change_origin == "reported":
        if not isinstance(intent, RequestUpdateIntent):
            raise InvalidPersonalTaskInput("只有已有事件可登记已报告改期")
        original = _existing({t.id: t for t in snapshot.tasks}, intent.task_id, intent.expected_version)
        planning = intent.patch.planning
        if (original.status not in ACTIVE or original.planning.kind != PersonalTaskKind.EVENT
                or not planning or not planning.event_time):
            raise InvalidPersonalTaskInput("只有未结束事件的时间变更可登记为已报告改期")
        # 网页提交的是整表。先限定到时间字段，再计算占用和联动，首轮直存与后续重算一致。
        fields = planning.model_dump(include={"kind", "event_time", "end_time"}, exclude_unset=True)
        intent = intent.model_copy(update={"patch": TaskPatch(planning=TaskPlanningInput.model_validate(fields))})
    if isinstance(intent, RequestCreateIntent):
        commands = intent.plan_items or [intent]
        keys = allocated_ids
    elif isinstance(intent, RequestBatchIntent):
        commands = intent.items
        keys = [cmd.task_id for cmd in commands]
        if any(not isinstance(cmd, (TaskUpdateAction, TaskStatusAction))
               or isinstance(cmd, TaskStatusAction) and cmd.status != "cancelled" for cmd in commands):
            raise InvalidPersonalTaskInput("日程组仅允许安排更新或明确取消")
    else:
        commands = [intent]
        keys = [intent.task_id]
    tasks, check, locked, unplaced, selections = _evaluate(
        snapshot, commands, keys, submission.constraints, submission.locked_task_ids)
    check.impacts.extend(submission.selections)
    if db is not None:
        linked_effects(db, snapshot, tasks, check)
    if isinstance(intent, RequestCreateIntent):
        for item, target in zip(commands, tasks, strict=True):
            for index, reminder in enumerate(item.reminders):
                if reminder.kind in START_REASONS:
                    start = target.planning.event_time if reminder.kind == "before_event" else target.planning.scheduled_time
                    if start is None or start.kind != "datetime":
                        continue  # 未排入的事项不能承诺提醒，写入时由原提醒服务校验规则。
                    rule = reminder.model_dump(mode="python", exclude_unset=True)
                    if next_fire_at(rule, target, snapshot.timezone, snapshot.as_of) is None:
                        check.linked_versions[f"reminder:{target.id}:new:{index}:paused"] = 1
                        check.impacts.append(f"“{item.title}”提前 {reminder.offset_minutes} 分钟的时刻已过，提醒将暂停")
                        continue
                if reminder.kind in START_REASONS or reminder.kind == "before_deadline":
                    anchor = "截止" if reminder.kind == "before_deadline" else "开始"
                    check.impacts.append(f"“{item.title}”将在{anchor}前 {reminder.offset_minutes} 分钟提醒")
                elif reminder.kind == "at":
                    at = datetime.fromisoformat(reminder.at).astimezone(snapshot.timezone)
                    check.impacts.append(f"“{item.title}”将在 {at.isoformat()} 提醒")
                else:
                    if reminder.kind == "before_date":
                        when = f"截止日期前 {reminder.days_before} 天" if reminder.days_before else "截止当天"
                    elif reminder.kind == "daily":
                        when = "每天"
                    elif reminder.kind == "weekly":
                        when = "每周" + "、".join("一二三四五六日"[day] for day in reminder.weekdays)
                    elif reminder.kind == "monthly":
                        when = f"每月 {reminder.day} 日"
                    else:
                        when = f"每年 {reminder.month} 月 {reminder.day} 日"
                    check.impacts.append(f"“{item.title}”将在{when} {reminder.local_time} 提醒")
        if intent.initial_followup:
            initial = intent.initial_followup
            check.impacts.append(f"跟进约定：{initial.agreement}")
            if initial.first_checkpoint:
                checkpoint = initial.first_checkpoint
                if checkpoint.at <= snapshot.as_of:
                    raise InvalidPersonalTaskInput("首个跟进节点已过，请重新选择时间")
                check.impacts.append(f"首个节点：{checkpoint.at.astimezone(snapshot.timezone).isoformat()} {checkpoint.purpose}")
    if isinstance(intent, RequestFollowupIntent):
        feedback = intent.feedback
        check.impacts.append(f"同时记录原反馈：{feedback.source_quote}")
        if "next_contact" in feedback.model_fields_set:
            contact = feedback.next_contact
            check.impacts.append(f"下次联系：{contact.at.astimezone(snapshot.timezone).isoformat()} {contact.purpose}"
                                 if contact else "取消原定的下次联系")
        if "contact_after" in feedback.model_fields_set:
            earliest = feedback.contact_after
            check.impacts.append(f"最早可联系：{earliest.astimezone(snapshot.timezone).isoformat()}"
                                 if earliest else "清除最早联系时间限制")
    frozen = [_freeze(c, target) for c, target in zip(commands, tasks, strict=True)]
    if isinstance(intent, RequestCreateIntent) and intent.plan_items:
        intent = intent.model_copy(update={"plan_items": frozen})
    elif isinstance(intent, RequestBatchIntent):
        intent = intent.model_copy(update={"items": frozen})
    else:
        intent = frozen[0]
    if submission.change_origin == "reported" and tasks[0].planning == original.planning:
        raise InvalidPersonalTaskInput("已报告改期必须包含实际的时间变化")
    return PreparedCalendar(intent, tasks, check, locked, unplaced, selections)


def check_proposal(snapshot: CalendarSnapshot, value: CalendarCheckInput, db: sqlite3.Connection) -> CalendarCheck:
    commands, keys = [], []
    for row in value.changes:
        if isinstance(row, ProposedCreate):
            keys.append(f"row:{row.row}")
            commands.append(PlanItem.model_validate(row.model_dump(exclude={"action", "row"}, exclude_unset=True)))
        elif isinstance(row, ProposedStatus):
            keys.append(row.task_id)
            commands.append(RequestStatusIntent(action="change_status", task_id=row.task_id,
                expected_version=row.expected_version, status=row.status,
                origin="web_reopen" if row.status == "pending" else None))
        else:
            keys.append(row.task_id)
            commands.append(TaskUpdateAction(action="update_task", task_id=row.task_id, expected_version=row.expected_version,
                patch=TaskPatch.model_validate(row.patch.model_dump(mode="json", exclude_unset=True)),
                constraints=row.constraints, priority=row.priority))
    targets, result, _, unplaced, _ = _evaluate(snapshot, commands, keys, value.constraints, value.locked_task_ids)
    linked_effects(db, snapshot, targets, result)
    result.violations.extend(unplaced)
    return result
