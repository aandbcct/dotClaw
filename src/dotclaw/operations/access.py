"""维护视图按原始归属和当前授权读取，一次请求内缓存可见性，不跨请求缓存。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Iterator

from ..awareness.reports import ReportService
from ..awareness.work import WorkView
from ..personal_tasks.notification_access import followup_visible
from ..runtime.adapters.run_repository import RunRepositoryAdapter
from ..runtime.application.ports import RunPersistenceError
from ..runtime.domain.facts import AgentRun, RunOriginKind
from ..runtime.domain.scope import RunScopeKind
from .inventory import Installation, MaintenanceError, member, trusted_path
from .usage_query import decode_business_ref


@contextmanager
def read_db(database: Path) -> Iterator[sqlite3.Connection]:
    """只读连接不创建丢失的业务库。一次响应的关联与计数共享读事务。"""
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        yield db


def safe_id(value: str) -> bool:
    try:
        return len(member(value).parts) == 1 and not any(ch in value for ch in "*?[]")
    except MaintenanceError:
        return False


class ReadScope:
    """通过任务、通知和关注的原判定，先过滤再汇总。被委派运行继承整个父链的限制。"""

    def __init__(self, db: sqlite3.Connection, install: Installation, reports: ReportService,
                 repository: RunRepositoryAdapter) -> None:
        self.db = db
        self.install = install
        self.reports = reports
        self.repository = repository
        self.work = WorkView(db, reports)
        self.runs: dict[str, AgentRun | None] = {}
        self.damaged: set[str] = set()
        self.partial = False

    def _job(self, job_id: str, execution: str | None) -> bool:
        if not self.db.execute("SELECT 1 FROM background_jobs WHERE id=?", (job_id,)).fetchone():
            return False
        links = self.db.execute("""SELECT attention_id,check_id FROM awareness_job_links
            WHERE job_id=? AND (execution_id IS NULL OR execution_id=? OR ? IS NULL)""",
                                (job_id, execution, execution))
        return all((not target or self.work.allowed("attention", target)) and
                   (not check or self.work.allowed("check", check)) for target, check in links)

    def _turn(self, run: AgentRun) -> bool:
        turn = self.db.execute("""SELECT id,user_message_id FROM assistant_turns
            WHERE assistant_id='personal' AND run_id=?""", (run.run_id,)).fetchone()
        if not turn or turn["user_message_id"] != run.input_message_id:
            return False
        return self._turn_links(turn)

    def failed_deliveries(self) -> int:
        """系统投递的失败次数也受原通知和后台来源的授权约束。"""
        rows = self.db.execute("""SELECT n.id,n.kind,n.background_execution_id,e.job_id
            FROM notification_deliveries d JOIN notifications n ON d.notification_id=n.id
            LEFT JOIN background_executions e ON n.background_execution_id=e.id WHERE d.status='failed'""")
        return sum(1 for key, kind, execution, job in rows if kind in ("reminder", "recovery_summary")
                   or (kind == "followup" and followup_visible(self.db, key, self.reports.visible))
                   or (kind == "background" and self._job(job, execution)))

    def history_queue(self) -> tuple[int, int, int, bool]:
        """用原批次、轮次和话题的证据过滤积压与失败，避免通过总数暴露已撤权内容。"""
        fragments = self.db.execute("""SELECT turn_id,count(*) FROM assistant_history_fragments
            WHERE process_state IN ('pending','claimed') GROUP BY turn_id""")
        pending = sum(count for turn, count in fragments if self._history_turn(turn))
        batches = self.db.execute("SELECT id,failure_stage FROM assistant_history_batches WHERE state='failed'")
        failed = [stage for key, stage in batches if self._history(key, None)]
        turns = self.db.execute("SELECT id FROM assistant_turns WHERE fragment_state='failed'")
        embeddings = self.db.execute("SELECT topic_id,summary_version FROM assistant_topic_embeddings WHERE state='failed'")
        index_failed = sum(self._history_turn(turn) for (turn,) in turns)
        index_failed += sum(self._topic(topic, version) for topic, version in embeddings)
        return pending, len(failed), index_failed, "prepare" in failed

    def _turn_links(self, turn: sqlite3.Row) -> bool:
        link = self.db.execute("""SELECT notification_id FROM assistant_input_links
            WHERE assistant_id='personal' AND input_message_id=?""", (turn["user_message_id"],)).fetchone()
        if link and (not link[0] or not followup_visible(self.db, link[0], self.reports.visible)):
            return False
        refs = self.db.execute("""SELECT kind,entity_id FROM assistant_turn_work_refs
            WHERE turn_id=? AND kind IN ('background_job','background_execution','artifact')""", (turn["id"],))
        for kind, entity_id in refs:
            if kind == "background_job":
                if not self._job(entity_id, None):
                    return False
            else:
                row = self.db.execute("""SELECT job_id,id FROM background_executions
                    WHERE id=CASE WHEN ?='artifact' THEN (SELECT execution_id FROM background_artifacts WHERE id=?)
                    ELSE ? END""", (kind, entity_id, entity_id)).fetchone()
                if not row or not self._job(row[0], row[1]):
                    return False
        return True

    def _history(self, batch: str, run_id: str | None) -> bool:
        row = self.db.execute("""SELECT frozen_input_json FROM assistant_history_batches
            WHERE assistant_id='personal' AND id=? AND (? IS NULL OR run_id=? OR EXISTS (
                SELECT 1 FROM json_each(attempts_json) WHERE json_extract(value,'$.run_id')=?))""",
                              (batch, run_id, run_id, run_id)).fetchone()
        if not row:
            return False
        frozen = json.loads(row[0])
        turn_ids = {item["ref"]["turn_id"] for field in ("sources", "backfill_sources", "overlap_sources")
                    for item in frozen[field]}
        for topic in frozen["topics"]:
            if topic["summary_version"] is not None and not self._topic(topic["id"], topic["summary_version"]):
                return False
        return bool(turn_ids) and all(self._history_turn(key) for key in turn_ids)

    def _history_turn(self, turn_id: str) -> bool:
        turn = self.db.execute("""SELECT id,user_message_id FROM assistant_turns
            WHERE assistant_id='personal' AND id=?""", (turn_id,)).fetchone()
        return bool(turn and self._turn_links(turn))

    def _topic(self, topic: str, version: int) -> bool:
        rows = self.db.execute("""SELECT f.turn_id FROM assistant_topic_summaries s
            JOIN json_each(s.source_fragment_ids_json) j LEFT JOIN assistant_history_fragments f ON f.id=j.value
            WHERE s.topic_id=? AND s.version=?""", (topic, version)).fetchall()
        return bool(rows) and all(self._history_turn(row[0]) for row in rows)

    def _allowed(self, run: AgentRun) -> bool:
        if run.parent_run_id:
            parent = self.find(run.parent_run_id)
            return bool(parent and run.origin.kind == RunOriginKind.DELEGATION
                        and run.scope.context_id == "delegation:" + run.run_id
                        and (parent.root_run_id or parent.run_id) == run.root_run_id
                        and parent.scope.kind == run.scope.kind and parent.scope.owner_id == run.scope.owner_id)
        if run.root_run_id and run.root_run_id != run.run_id:
            return False
        if run.origin.kind == RunOriginKind.DELEGATION:
            return False
        if run.scope.kind == RunScopeKind.SESSION:
            key = run.scope.owner_id
            return bool(safe_id(key) and run.projection_session_id == key
                        and trusted_path(self.install.sessions / key / "session.json").is_file())
        if run.scope.kind == RunScopeKind.BACKGROUND:
            execution = self.db.execute("""SELECT id,job_id FROM background_executions
                WHERE run_id=? AND job_id=? AND id=?""",
                                        (run.run_id, run.scope.owner_id, run.scope.context_id)).fetchone()
            return bool(execution and self._job(execution["job_id"], execution["id"]))
        if run.scope.kind != RunScopeKind.ASSISTANT or run.scope.owner_id != "personal":
            return False
        ref = run.origin.reference_id
        if run.origin.kind == RunOriginKind.ASSISTANT_FOLLOWUP:
            # 同一检查可能已有重试。当前和历史运行都必须能反查到原始检查。
            return bool(ref and run.scope.context_id == "followup:" + ref and self.work.allowed("check", ref)
                        and self.db.execute("""SELECT 1 FROM followup_checks WHERE id=? AND
                            (run_id=? OR EXISTS (SELECT 1 FROM json_each(attempts_json)
                              WHERE json_extract(value,'$.run_id')=?))""", (ref, run.run_id, run.run_id)).fetchone())
        if run.origin.kind == RunOriginKind.ASSISTANT_HISTORY:
            return bool(ref and self._history(ref, run.run_id))
        return self._turn(run)

    def find(self, run_id: str) -> AgentRun | None:
        """仅加载单个摘要；找不到、无法证明归属和循环归属均不暴露标识。"""
        if run_id in self.runs:
            return self.runs[run_id]
        self.runs[run_id] = None
        if not safe_id(run_id):
            return None
        try:
            trusted_path(self.install.runtime / "runs" / run_id / "run.json")
            run = self.repository._find_run_sync(run_id)
            if run and run.run_id == run_id and self._allowed(run):
                self.runs[run_id] = run
        except (RunPersistenceError, ValueError, UnicodeError, KeyError, TypeError):
            self.damaged.add(run_id)
            self.partial = True
        except (OSError, MaintenanceError):
            self.partial = True
        return self.runs[run_id]

    def metering(self, row: dict) -> bool:
        """独立向量化可以没有运行；有归属记录时不允许移除归属后降成匿名消费。"""
        # 可识别的运行先按当前权限判定。不能通过隐藏行的坏引用探测它是否存在。
        run_id = row["run_id"]
        run = None
        if isinstance(run_id, str) and run_id:
            run = self.find(run_id)
            if not run:
                return False
        ref = decode_business_ref(row)
        if isinstance(ref, list):
            # 同批索引只展示一笔用量，不在响应中传播内部话题集合。
            row["business_ref"] = None
            return all(self._topic(topic, version) for topic, version in ref)
        if run:
            # 即使运行可见，也不能借它展示另一批次、检查或后台执行的标识。
            return bool((not row["root_run_id"] or row["root_run_id"] == (run.root_run_id or run_id))
                        and row["scope_kind"] == run.scope.kind and row["origin"] == run.origin.kind
                        and (ref is None or ref == run.origin.reference_id))
        if row["root_run_id"]:
            return False
        if row["origin"] == RunOriginKind.ASSISTANT_HISTORY and ref:
            return self._history(ref, None)
        return not (row["scope_kind"] or ref or row["origin"])

    def list_runs(self) -> list[AgentRun]:
        folder = trusted_path(self.install.runtime / "runs")
        if not folder.exists():
            return []
        result = []
        for path in folder.iterdir():
            if path.is_dir() and (run := self.find(path.name)):
                result.append(run)
        return result
