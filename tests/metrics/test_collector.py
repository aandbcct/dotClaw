"""用运行日志的真实事件入口验证采集、输出开关与会话隔离。"""

from dotclaw.config.settings import JournalConfig
from dotclaw.journal.events import EventType
from dotclaw.journal.journal import Journal
from dotclaw.journal.storage import load_snapshot


def test_batch_reaches_snapshot_without_trace(tmp_path, monkeypatch):
    # 构建快照时只在临时目录查找配置文件。
    monkeypatch.chdir(tmp_path)
    config = JournalConfig(trace_dir=str(tmp_path), console=False, trace=False, snapshot=True)
    journal = Journal()
    journal.session_start("first", "model", config, conversation_id="first-run")
    for _ in range(10_000):
        journal.memory_write("note", "success")
    journal.session_end("success")
    journal.finalize()

    first = load_snapshot(tmp_path / "first" / "first-run" / "snapshot.json")
    assert first.memory.total_writes == 10_000
    assert first.memory.write_failures == 0
    assert first.memory.writes_by_type == {"note": 10_000}

    journal.session_start("second", "model", config, conversation_id="second-run")
    journal.memory_write("profile", "error")
    journal.session_end("success")
    journal.finalize()
    second = load_snapshot(tmp_path / "second" / "second-run" / "snapshot.json")
    assert second.memory.writes_by_type == {"profile": 1}
    assert second.memory.write_failures == 1
    assert not list(tmp_path.rglob("trace.jsonl"))
    assert not list(tmp_path.rglob("report.json"))


def test_console_failure_warns_once_and_keeps_collecting(tmp_path, monkeypatch, caplog):
    def broken_console(event):
        raise OSError("控制台不可写")

    monkeypatch.setattr("dotclaw.journal.sinks.console.console_sink", broken_console)
    monkeypatch.setattr("dotclaw.journal.journal._warned", set())
    config = JournalConfig(trace_dir=str(tmp_path), console=True, trace=False, snapshot=False)
    journal = Journal()
    assert journal._events == []
    journal.session_start("session", "model", config)
    journal.error("ERROR", "worker", "first")
    journal.error("ERROR", "worker", "second")
    errors = [event.data["message"] for event in journal._events if event.event_type == EventType.ERROR]
    assert errors == ["first", "second"]
    assert caplog.text.count("控制台不可写") == 1
    journal.finalize()
    assert not list(tmp_path.iterdir())
