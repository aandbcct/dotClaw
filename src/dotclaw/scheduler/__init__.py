"""Scheduler 模块"""

__all__ = ["ReminderScheduler"]

def __getattr__(name: str):
    """按需加载提醒调度器，避免导入日历规则时触发业务循环导入。"""
    if name == "ReminderScheduler":
        from .reminder_scheduler import ReminderScheduler

        return ReminderScheduler
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
