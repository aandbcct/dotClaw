"""历史模型：严格区分原文事实、派生资料和恢复控制记录。"""

from datetime import datetime, timedelta
import json
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, AfterValidator, model_validator


def _nonblank(value: str) -> str:
    if not value.strip():
        raise ValueError("文本不能为空白")
    return value


def _utc(value: str) -> str:
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", value) is None:
        raise ValueError("时间必须是 UTC RFC3339")
    datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value


Text = Annotated[str, Field(min_length=1), AfterValidator(_nonblank)]
Stamp = Annotated[str, AfterValidator(_utc)]
Title = Annotated[Text, Field(max_length=80)]
Scope = Annotated[Text, Field(max_length=300)]
WorkKind = Literal["personal_task", "reminder", "background_job", "background_execution", "artifact"]
BatchState = Literal["prepared", "running", "committed", "failed", "obsolete"]
FailureStage = Literal["prepare", "model", "validation", "commit"]


class HistoryModel(BaseModel):
    """拒绝隐式类型转换及未定义字段的历史边界模型。"""
    model_config = ConfigDict(extra="forbid", strict=True)


class HistoryTarget(HistoryModel):
    """可直接展开的历史目标。"""
    kind: Literal["topic", "turn", "episode"]
    id: Text


class HistorySourceRef(HistoryModel):
    """按 Python 字符偏移定位的原文引用。"""
    turn_id: Text
    raw_revision: int = Field(ge=1)
    role: Literal["user", "assistant"]
    start_char: int = Field(ge=0)
    end_char: int = Field(ge=1)
    fragment_id: Text | None = None

    @model_validator(mode="after")
    def ordered_range(self):
        if self.end_char <= self.start_char:
            raise ValueError("原文范围必须非空且有序")
        return self


class HistoryWorkRef(HistoryModel):
    """既有业务对象的精确引用，不复制其状态。"""
    kind: WorkKind
    entity_id: Text


class AssistantReceiptRef(HistoryModel):
    kind: Literal["assistant_operation"]
    operation_key: Text


class RuntimeReceiptRef(HistoryModel):
    kind: Literal["runtime_tool"]
    run_id: Text
    call_id: Text


class BackgroundReceiptRef(HistoryModel):
    kind: Literal["background_source"]
    job_id: Text


ReceiptRef = Annotated[AssistantReceiptRef | RuntimeReceiptRef | BackgroundReceiptRef, Field(discriminator="kind")]


class TurnWorkRef(HistoryWorkRef):
    """某次运行已核对的工作操作及证据。"""
    turn_id: Text
    run_id: Text
    call_id: Text
    relation: Literal["created", "updated", "read"]
    source_receipt_ref: ReceiptRef


class SummaryItem(HistoryModel):
    text: Annotated[Text, Field(max_length=400)]
    source_ids: list[Text] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def unique_sources(self):
        if len(set(self.source_ids)) != len(self.source_ids):
            raise ValueError("结论来源不得重复")
        return self


class TopicSummary(HistoryModel):
    """带真实来源的有界话题概要。"""
    goal: SummaryItem | None
    confirmed: list[SummaryItem]
    proposals: list[SummaryItem]
    open_questions: list[SummaryItem]
    related_work: list[HistoryWorkRef] = Field(max_length=20)

    @model_validator(mode="after")
    def bounded_items(self):
        if len(self.items()) > 20:
            raise ValueError("概要文本项合计不得超过20")
        if len({(w.kind, w.entity_id) for w in self.related_work}) != len(self.related_work):
            raise ValueError("概要工作引用不得重复")
        return self

    def items(self) -> list[SummaryItem]:
        return ([self.goal] if self.goal else []) + self.confirmed + self.proposals + self.open_questions


class ManifestTurn(HistoryModel):
    turn_id: Text
    raw_revision: int = Field(ge=1)


class ManifestTopic(HistoryModel):
    topic_id: Text
    summary_version: int | None = Field(default=None, ge=1)


class ContextManifest(HistoryModel):
    """接受时实际选用的历史资料版本与裁剪计数。"""
    episode_id: Text
    turns: list[ManifestTurn] = Field(default_factory=list)
    exploration_reports: list[int] = Field(default_factory=list)
    topics: list[ManifestTopic] = Field(default_factory=list)
    continue_ref: HistoryTarget | None = None
    omitted_turns: int = Field(default=0, ge=0)
    omitted_tokens: int = Field(default=0, ge=0)


class HistoryState(HistoryModel):
    assistant_id: Text
    current_episode_id: Text | None = None
    focus_topic_id: Text | None = None
    focus_turn_seq: int | None = Field(default=None, ge=1)
    focus_version: int = Field(default=1, ge=1)
    model_id: str = ""
    revision: int = Field(default=1, ge=1)


def episode_idle_deadline(last_finished_at: str) -> datetime:
    """页面展示和新消息分段共用上一轮实际结束后的空闲期限。"""
    return datetime.fromisoformat(last_finished_at) + timedelta(minutes=30)


class HistoryEpisode(HistoryModel):
    """仅用于分组原文的时间段。"""
    id: Text
    assistant_id: Text
    title: Title
    title_kind: Literal["fallback", "generated"] = "fallback"
    started_at: Stamp
    last_finished_at: Stamp | None = None
    closed_at: Stamp | None = None
    revision: int = Field(default=1, ge=1)
    title_batch_id: Text | None = None


class HistoryTurn(HistoryModel):
    """输入、终态回答及稳定运行定位的原文权威记录。"""
    seq: int = Field(default=0, ge=0)
    id: Text
    assistant_id: Text
    episode_id: Text
    client_request_id: Text
    request_hash: Text
    user_message_id: Text
    run_id: Text
    user_text: Text
    assistant_text: str | None = None
    accepted_at: Stamp
    finished_at: Stamp | None = None
    phase: Literal["preparing", "active", "ended"] = "preparing"
    outcome: Literal["completed", "failed", "cancelled", "abandoned"] | None = None
    error_code: str | None = None
    error_message: str | None = None
    raw_revision: int = Field(default=1, ge=1)
    tokenizer_encoding: Text
    fragment_state: Literal["pending", "ready", "failed"] = "pending"
    fragment_error: str | None = None
    frozen_request_json: Text | None = None
    context_manifest: ContextManifest
    continue_ref: HistoryTarget | None = None

    @model_validator(mode="after")
    def coherent_phase(self):
        if (self.phase == "ended") != (self.outcome is not None and self.finished_at is not None):
            raise ValueError("终态轮次必须具备结果与结束时间")
        if self.phase != "ended" and (self.outcome is not None or self.finished_at is not None):
            raise ValueError("活动轮次不得含终态结果")
        if self.phase == "preparing" and self.frozen_request_json is None:
            raise ValueError("准备中轮次必须保留冻结请求")
        if self.phase != "preparing" and self.frozen_request_json is not None:
            raise ValueError("已准备轮次不得保留接入请求副本")
        if self.context_manifest.episode_id != self.episode_id:
            raise ValueError("资料清单的段归属不一致")
        return self


class HistoryFragment(HistoryModel):
    """可重建的原文偏移和独立整理进度。"""
    id: Text
    turn_id: Text
    raw_revision: int = Field(ge=1)
    role: Literal["user", "assistant"]
    start_char: int = Field(ge=0)
    end_char: int = Field(ge=1)
    tokens: int = Field(ge=1, le=1024)
    order_in_turn: int = Field(ge=0)
    process_state: Literal["pending", "claimed", "processed", "deferred", "failed"] = "pending"
    deferred_topic_ids: list[Text] = Field(default_factory=list)
    batch_id: Text | None = None

    @model_validator(mode="after")
    def coherent_range(self):
        if self.start_char >= self.end_char:
            raise ValueError("片段范围无效")
        if (self.process_state == "deferred") != bool(self.deferred_topic_ids):
            raise ValueError("等待状态必须具备等待话题")
        return self


class HistoryTopic(HistoryModel):
    id: Text
    assistant_id: Text
    title: Title
    scope_text: Scope
    revision: int = Field(ge=1)
    summary_version: int | None = Field(default=None, ge=1)
    summary_state: Literal["missing", "ready", "dirty"] = "missing"
    created_at: Stamp
    updated_at: Stamp

    @model_validator(mode="after")
    def ready_version(self):
        if self.summary_state == "ready" and self.summary_version is None:
            raise ValueError("有效话题必须有概要版本")
        return self


class CorrectionNote(HistoryModel):
    correction_id: Text
    topic_id: Text
    source_quote: Text
    note: Annotated[Text, Field(max_length=2000)]


class BatchSource(HistoryModel):
    id: Text
    ref: HistorySourceRef
    content: str = Field(min_length=1)
    turn_seq: int = Field(ge=1)
    episode_id: Text
    turn_outcome: Literal["completed", "failed", "cancelled", "abandoned"]
    correction_notes: list[CorrectionNote]


class BatchTopic(HistoryModel):
    id: Text
    revision: int = Field(ge=1)
    summary_version: int | None = Field(ge=1)
    summary_state: Literal["missing", "ready", "dirty"]
    title: Title
    scope_text: Scope
    summary: TopicSummary | None

    @model_validator(mode="after")
    def current_summary(self):
        if self.summary_state != "ready" and (self.summary is not None or self.summary_version is not None):
            raise ValueError("失效概要不得进入模型输入")
        if self.summary_state == "ready" and (self.summary is None or self.summary_version is None):
            raise ValueError("有效概要必须有正文和版本")
        return self


class BatchEpisode(HistoryModel):
    id: Text
    revision: int = Field(ge=1)
    title: Title


class RebuildInput(HistoryModel):
    topic_id: Text
    target_revision: int = Field(ge=1)
    cursor: int = Field(ge=0)
    next_cursor: int = Field(ge=1)
    total_sources: int = Field(ge=1)
    prior_draft: TopicSummary | None

    @model_validator(mode="after")
    def ordered_page(self):
        if not self.cursor < self.next_cursor <= self.total_sources:
            raise ValueError("重建页游标无效")
        return self


class FrozenBatchInput(HistoryModel):
    """后台模型的有界且可恢复的完整输入。"""
    schema_version: Literal[1, 2, 3] = 3
    kind: Literal["incremental", "rebuild"]
    sources: list[BatchSource] = Field(min_length=1)
    overlap_sources: list[BatchSource]
    backfill_sources: list[BatchSource]
    topics: list[BatchTopic] = Field(max_length=6)
    work_refs: list[HistoryWorkRef]
    episodes: list[BatchEpisode]
    cutoff_seq: int = Field(ge=1)
    model_id: Text
    tokenizer_encoding: Text
    prompt_version: Text
    rebuild: RebuildInput | None

    @model_validator(mode="after")
    def coherent_sources(self):
        sources = self.sources + self.overlap_sources + self.backfill_sources
        if len({s.id for s in sources}) != len(sources):
            raise ValueError("三类输入来源必须去重")
        if len({t.id for t in self.topics}) != len(self.topics) or len({e.id for e in self.episodes}) != len(self.episodes):
            raise ValueError("输入话题和交谈段必须去重")
        if any(s.turn_seq > self.cutoff_seq for s in sources):
            raise ValueError("来源超出冻结截止位置")
        if (self.kind == "rebuild") != (self.rebuild is not None):
            raise ValueError("批次种类与重建控制不一致")
        return self


class ExistingTopicRef(HistoryModel):
    kind: Literal["existing"]
    id: Text
    expected_revision: int = Field(ge=1)


class NewTopicRef(HistoryModel):
    kind: Literal["new"]
    key: Text


class TopicProposal(HistoryModel):
    ref: Annotated[ExistingTopicRef | NewTopicRef, Field(discriminator="kind")]
    title: Title
    scope_text: Scope
    add_source_ids: list[Text]
    summary: TopicSummary


class DeferredSource(HistoryModel):
    source_id: Text
    topic_ids: list[Text] = Field(min_length=1)


class EpisodeTitle(HistoryModel):
    episode_id: Text
    expected_revision: int = Field(ge=1)
    title: Title


class HistoryBatchProposal(HistoryModel):
    """系统补齐冻结版本后用于校验和持久化的严格建议。"""
    topics: list[TopicProposal] = Field(max_length=6)
    unassigned_source_ids: list[Text]
    deferred_sources: list[DeferredSource]
    episode_titles: list[EpisodeTitle]

    @model_validator(mode="after")
    def unique_outputs(self):
        keys = [(t.ref.kind, t.ref.id if isinstance(t.ref, ExistingTopicRef) else t.ref.key) for t in self.topics]
        if len(set(keys)) != len(keys) or sum(t.ref.kind == "new" for t in self.topics) > 4:
            raise ValueError("重复话题或新话题超过4个")
        for ids in [self.unassigned_source_ids, [d.source_id for d in self.deferred_sources], [e.episode_id for e in self.episode_titles]] + [t.add_source_ids for t in self.topics] + [d.topic_ids for d in self.deferred_sources]:
            if len(ids) != len(set(ids)):
                raise ValueError("输出引用不得重复")
        return self


def parse_batch_output(content: str, frozen: FrozenBatchInput) -> HistoryBatchProposal:
    """严格解析模型协议；v2的提交版本只能来自本批冻结输入。"""
    data = json.loads(content)
    topics = {topic.id: topic.revision for topic in frozen.topics}
    episodes = {episode.id: episode.revision for episode in frozen.episodes}
    if frozen.schema_version >= 2 and isinstance(data, dict):
        for item in data.get("topics", []) if isinstance(data.get("topics"), list) else []:
            if isinstance(item, dict) and isinstance(item.get("ref"), dict):
                ref = item["ref"]
                if "expected_revision" in ref:
                    raise ValueError("v2模型不得提供话题版本")
                if ref.get("kind") == "existing":
                    if not isinstance(ref.get("id"), str) or ref["id"] not in topics:
                        raise ValueError("话题不在冻结输入")
                    ref["expected_revision"] = topics[ref["id"]]
        for item in data.get("episode_titles", []) if isinstance(data.get("episode_titles"), list) else []:
            if isinstance(item, dict):
                if "expected_revision" in item:
                    raise ValueError("v2模型不得提供标题版本")
                if not isinstance(item.get("episode_id"), str) or item["episode_id"] not in episodes:
                    raise ValueError("交谈段不在冻结输入")
                item["expected_revision"] = episodes[item["episode_id"]]
    proposal = HistoryBatchProposal.model_validate(data)
    for item in proposal.topics:
        if isinstance(item.ref, ExistingTopicRef) and topics.get(item.ref.id) != item.ref.expected_revision:
            raise ValueError("话题不在冻结输入或引用版本不一致")
    for item in proposal.episode_titles:
        if episodes.get(item.episode_id) != item.expected_revision:
            raise ValueError("标题不在冻结输入或引用版本不一致")
    return proposal


class BatchAttempt(HistoryModel):
    attempt: int = Field(ge=1)
    run_id: Text
    state: BatchState
    failure_stage: FailureStage | None
    error_code: str | None
    error_message: str | None
    started_at: Stamp | None
    finished_at: Stamp | None


class HistoryBatch(HistoryModel):
    id: Text
    assistant_id: Text
    kind: Literal["incremental", "rebuild"]
    state: BatchState = "prepared"
    attempt: int = Field(default=1, ge=1)
    run_id: Text
    attempt_started_at: Stamp | None = None
    attempts: list[BatchAttempt] = Field(default_factory=list)
    frozen_input: FrozenBatchInput
    frozen_request_json: Text
    result: HistoryBatchProposal | None = None
    failure_stage: FailureStage | None = None
    error_code: str | None = None
    error_message: str | None = None
    created_at: Stamp
    finished_at: Stamp | None = None

    @model_validator(mode="after")
    def coherent_attempt(self):
        if self.kind != self.frozen_input.kind:
            raise ValueError("批次种类必须与冻结输入一致")
        if (self.state in ("committed", "failed", "obsolete")) != (self.finished_at is not None):
            raise ValueError("批次终态必须具备结束时间")
        if self.state == "failed" and self.failure_stage is None:
            raise ValueError("失败批次必须标明阶段")
        if [a.attempt for a in self.attempts] != list(range(1, self.attempt)):
            raise ValueError("必须保留连续完整的旧尝试")
        if any(a.run_id == self.run_id or a.finished_at is None for a in self.attempts):
            raise ValueError("旧尝试必须收口且不能复用当前运行")
        return self


class CorrectionCommand(HistoryModel):
    topic_id: Text
    expected_revision: int = Field(ge=1)
    source_quote: Text
    note: Annotated[Text, Field(max_length=2000)]
    add_fragment_ids: list[Text] = Field(default_factory=list)
    remove_fragment_ids: list[Text] = Field(default_factory=list)

    @model_validator(mode="after")
    def disjoint_sources(self):
        if set(self.add_fragment_ids) & set(self.remove_fragment_ids):
            raise ValueError("同一片段不能同时加入和移除")
        if any(len(ids) != len(set(ids)) for ids in (self.add_fragment_ids, self.remove_fragment_ids)):
            raise ValueError("更正片段不得重复")
        return self


class HistoryFocusInput(HistoryModel):
    """显式选择或清空本段焦点，不改变永久来源归属。"""
    topic_id: Text | None


class FocusReceipt(HistoryModel):
    kind: Literal["focus"] = "focus"
    topic_id: Text | None
    focus_turn_seq: int = Field(ge=1)
    focus_version: int = Field(ge=1)


class CorrectionReceipt(HistoryModel):
    kind: Literal["correct"] = "correct"
    correction_id: Text
    topic_id: Text
    new_revision: int = Field(ge=1)


class HistoryErrorReceipt(HistoryModel):
    kind: Literal["error"] = "error"
    code: Text
    message: Text


HistoryReceipt = Annotated[FocusReceipt | CorrectionReceipt | HistoryErrorReceipt, Field(discriminator="kind")]


class HistoryOperation(HistoryModel):
    operation_key: Text
    assistant_id: Text
    run_id: Text
    call_id: Text
    operation: Literal["focus", "correct"]
    arguments_hash: Text
    receipt: HistoryReceipt
    created_at: Stamp


class RawCursor(HistoryModel):
    v: Literal[1] = 1
    target: HistoryTarget
    through_seq: int = Field(ge=1)
    next_seq: int = Field(ge=1)
    role: Literal["user", "assistant"]
    char_offset: int = Field(ge=0)
    raw_revision: int = Field(ge=1)


class TopicCursor(HistoryModel):
    v: Literal[1] = 1
    target: HistoryTarget
    topic_revision: int = Field(ge=1)
    turn_seq: int = Field(ge=1)
    role: Literal["user", "assistant"]
    start_char: int = Field(ge=0)
    fragment_id: Text


class HistoryCoverage(HistoryModel):
    linked_fragments: int = Field(ge=0)
    covered_fragments: int = Field(ge=0)
    pending_fragments: int = Field(ge=0)
    failed_fragments: int = Field(ge=0)
    global_unorganized_turns: int = Field(ge=0)
    scope: Literal["topic", "turn", "episode"]


class TopicRebuild(HistoryModel):
    """被更正话题的固定来源集合与尚未公开的滚动草稿。"""
    topic_id: Text
    target_revision: int = Field(ge=1)
    source_ids: list[Text]
    cursor: int = Field(ge=0)
    pending_turn_id: Text | None
    draft_summary: TopicSummary | None
    applied_batch_ids: list[Text]
    state: Literal["pending", "running", "failed"]
    last_error: str | None


class TopicEmbedding(HistoryModel):
    topic_id: Text
    summary_version: int = Field(ge=1)
    model_key: str
    dimensions: int = Field(ge=0)
    vector_blob: bytes | None
    state: Literal["pending", "ready", "failed", "disabled"]
    error: str | None
    updated_at: Stamp

    @model_validator(mode="after")
    def ready_vector(self):
        if self.state == "ready" and (self.vector_blob is None or self.dimensions < 1):
            raise ValueError("有效向量必须具备维度与内容")
        return self


class HistorySearchQuery(HistoryModel):
    query: str = Field(max_length=500)
    kind: Literal["all", "topic", "raw"] = "all"
    after: Stamp | None = None
    before: Stamp | None = None
    work_ref: HistoryWorkRef | None = None
    limit: int = Field(default=8, ge=1, le=10)

    @model_validator(mode="after")
    def query_or_filter(self):
        if not self.query.strip() and self.after is None and self.before is None and self.work_ref is None:
            raise ValueError("空查询必须有时间或工作引用过滤")
        if self.after is not None and self.before is not None and datetime.fromisoformat(self.after.replace("Z", "+00:00")) >= datetime.fromisoformat(self.before.replace("Z", "+00:00")):
            raise ValueError("时间范围必须为非空半开区间")
        return self


class HistoryReadQuery(HistoryModel):
    target: HistoryTarget
    cursor: Text | None = None
    max_tokens: int = Field(default=2048, ge=256, le=4096)


class RetrievalStatus(HistoryModel):
    mode: Literal["hybrid", "keyword_only"]
    embedding: Literal["ready", "not_configured", "failed", "not_used"]
    error_code: str | None
    error_message: str | None


class HistoryCandidate(HistoryModel):
    kind: Literal["topic", "raw"]
    id: Text
    read_target: HistoryTarget
    read_cursor: Text | None
    title: str | None
    excerpt: str = Field(max_length=300)
    source_refs: list[HistorySourceRef] = Field(max_length=3)
    summary_version: int | None = Field(ge=1)
    summary_state: Literal["missing", "ready", "dirty"] | None
    updated_at: Stamp
    work_refs: list[HistoryWorkRef]
    organized: bool


class HistorySearchResult(HistoryModel):
    items: list[HistoryCandidate] = Field(max_length=10)
    truncated: bool
    retrieval_status: RetrievalStatus


class HistoryReadRecord(HistoryModel):
    ref: HistorySourceRef
    episode_id: Text
    turn_seq: int = Field(ge=1)
    accepted_at: Stamp
    outcome: Literal["completed", "failed", "cancelled", "abandoned"] | None
    text: str


class HistoryReadCorrection(HistoryModel):
    id: Text
    source_ref: HistorySourceRef
    note: Annotated[Text, Field(max_length=2000)]


class HistoryRawHint(HistoryModel):
    """关联用户轮次首尾的原文导航，不代表整轮都属于话题。"""
    read_target: HistoryTarget
    first: Annotated[Text, Field(max_length=80)]
    first_ref: HistorySourceRef
    last: Annotated[Text, Field(max_length=80)] | None
    last_ref: HistorySourceRef | None
    last_read_cursor: Text | None


class HistoryReadResult(HistoryModel):
    target: HistoryTarget
    topic_revision: int | None = Field(ge=1)
    raw_hints: list[HistoryRawHint] = Field(default_factory=list, max_length=2)
    summary: TopicSummary | None
    summary_version: int | None = Field(ge=1)
    summary_state: Literal["missing", "ready", "dirty"] | None
    corrections: list[HistoryReadCorrection]
    records: list[HistoryReadRecord]
    work_refs: list[HistoryWorkRef]
    coverage: HistoryCoverage
    next_cursor: Text | None
