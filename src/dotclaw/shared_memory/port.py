"""宿主与个人记忆 Hub 之间的异步端口。"""

from typing import Annotated, Literal, Protocol, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

type Purpose = Literal["auto", "explicit", "history"]
type Use = Literal["normal", "quiet", "archived", "outdated"]
type Outcome = Literal["saved", "raw", "ambiguous", "conflict", "skipped"]
type Id = Annotated[str, Field(min_length=1)]
type Span = tuple[int, int]


class HubError(Exception):
    """只向调用方暴露分类，不携带原请求或远端错误正文。"""

    def __init__(self, code: str):
        self.code = code
        self.retryable = code == "unavailable"
        super().__init__(code)


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Context(_Request):
    recent: str | None = None
    role: str | None = None
    task: str | None = None
    objects: list[Id] | None = None
    conditions: dict[str, str] | None = None


class RecallRequest(_Request):
    query: str
    purpose: Purpose = "auto"
    raw_limit: int = 0
    limit: int | None = None
    procedure_limit: int | None = None
    workspace: str | None = None
    context: Context | None = None


class ReadRequest(_Request):
    memory_id: Id
    view: Literal["current", "history", "exact"] = "exact"
    purpose: Purpose = "auto"
    cursor: str | None = None
    limit: int | None = None


class SourceRequest(_Request):
    source_id: Id | None = None
    file_version: Id | None = None
    purpose: Purpose = "auto"
    start: int | None = None
    end: int | None = None
    context_turns: int | None = None
    page: int | None = None
    cursor: str | None = None

    @model_validator(mode="after")
    def check_location(self) -> Self:
        if (self.source_id is None) == (self.file_version is None):
            raise ValueError("须指定原话或文件版本之一")
        if (self.start is None) != (self.end is None):
            raise ValueError("须同时给出起止位置")
        return self


class Session(_Request):
    client: Id
    session: Id


class Speaker(_Request):
    message: Id
    role: Literal["user", "assistant"]
    at: int
    actor: Id | None = None


class Source(Session, Speaker):
    pass


class Reference(_Request):
    memory_id: Id
    span: Span | None = None


class Message(Speaker):
    content: str
    references: list[Reference] | None = None
    denied_spans: list[Span] | None = None


class WriteRequest(_Request):
    request_id: Id
    mode: Literal["auto", "remember", "correct", "quiet", "resume", "outdated", "archive"]
    source: Source | Session
    wait: bool = False
    content: str | None = None
    messages: list[Message] | None = Field(default=None, min_length=1)
    span: Span | None = None
    target: Id | None = None
    replacement: str | None = None
    expected_use: Use | None = None
    context: Context | None = None
    requester_id: Id | None = None

    @model_validator(mode="after")
    def check_source(self) -> Self:
        single = isinstance(self.source, Source)
        if single != (self.content is not None) or single == (self.messages is not None):
            raise ValueError("单条原文和整轮消息须与来源一致")
        if self.mode != "auto" and (not single or self.source.role != "user"):
            raise ValueError("明确操作须引用本人原话")
        if self.mode not in ("auto", "remember") and not self.target:
            raise ValueError("维护须指定所见版本")
        if self.mode == "correct" and not self.replacement:
            raise ValueError("更正须给出新正文")
        if self.mode in ("quiet", "resume", "outdated", "archive") and not self.expected_use:
            raise ValueError("用途变更须提供所见状态")
        return self


class _Response(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)


class Conversation(_Response):
    retired_claims: list[str] | None = None
    source_id: Id
    role: str
    memory_at: int | None
    span: Span
    content: str
    actor: str | None = None


class ConversationItem(Conversation):
    is_anchor: bool


class ConversationResult(_Response):
    memory_id: Id
    session_id: str
    conversations: list[ConversationItem]


class Passage(_Response):
    page: int | None = None
    span: Span
    content: str
    memory_ids: list[Id]


class FileResult(_Response):
    file_version: Id
    items: list[Passage]
    truncated: bool
    next_cursor: str | None


class TextEvidence(_Response):
    source_id: Id
    span: Span


class FileEvidence(_Response):
    file_version: Id
    page: int | None = None
    span: Span | None = None


class Entity(_Response):
    id: Id
    role: str


class Current(_Response):
    memory_id: Id
    content: str
    use: Use


class MemoryItem(Current):
    fact_id: Id
    kind: str
    memory_at: int | None
    source_ids: list[Id]
    role: str
    mood: Literal["reported", "possible", "proposed", "committed", "observed", "inferred"]
    state: Literal["current", "disputed", "historical", "archived", "outdated"]
    objects: list[Id]
    actor: str | None = None
    creator_id: str | None = None
    entities: list[Entity] = []
    evidence: list[TextEvidence | FileEvidence] = []
    path: list[Id] = []


class MemoryGroups(_Response):
    normal: list[MemoryItem]
    profile: list[MemoryItem]
    procedures: list[MemoryItem]


class ObjectMatch(_Response):
    id: Id
    name: str
    basis: Id
    snippet: str


class Link(_Response):
    from_id: Id = Field(alias="from")
    from_name: str
    relation: str
    to: Id
    to_name: str
    basis: list[Id] = Field(min_length=1)


class RecallResult(_Response):
    memories: MemoryGroups
    conversations: list[Conversation]
    truncated: bool
    objects: list[ObjectMatch] | None = None
    links: list[Link] = []

    @model_validator(mode="after")
    def check_links(self) -> Self:
        groups = self.memories
        versions = {m.memory_id for group in (groups.normal, groups.profile, groups.procedures) for m in group}
        if any(not versions.issuperset(link.basis) for link in self.links):
            raise ValueError("关系缺少同批版本依据")
        return self


class History(_Response):
    items: list[MemoryItem]
    truncated: bool
    next_cursor: str | None


class NoCurrent(_Response):
    state: Literal["no_current"]


class Disputed(_Response):
    state: Literal["disputed"]
    items: list[MemoryItem]


type ReadResult = MemoryItem | NoCurrent | Disputed | History
type SourceResult = ConversationResult | FileResult


class Change(_Response):
    memory_id: Id
    fact_id: Id


class Part(_Response):
    message: Id
    span: Span
    outcome: Outcome
    memory_id: Id | None = None
    reused: bool = False


class WriteResult(_Response):
    outcome: Outcome
    changes: list[Change]
    current: Current | None = None
    parts: list[Part] = []
    reused: bool = False


class Receipt(_Response):
    request_id: Id
    status: Literal["pending", "running", "done", "failed"]
    attempts: int
    raw_only: bool
    result: WriteResult | None
    error: str | None
    created_at: int
    updated_at: int
    retryable: bool | None = None

    @model_validator(mode="after")
    def check_status(self) -> Self:
        if (self.status == "done") != (self.result is not None):
            raise ValueError("回执与完成状态不符")
        if self.status == "failed" and (self.error is None or self.retryable is None):
            raise ValueError("失败回执缺少错误或重试标记")
        return self


class SharedMemoryPort(Protocol):
    async def connect(self) -> None: ...
    async def recall(self, request: RecallRequest) -> RecallResult: ...
    async def read(self, request: ReadRequest) -> ReadResult: ...
    async def source(self, request: SourceRequest) -> SourceResult: ...
    async def submit(self, request: WriteRequest) -> Receipt: ...
    async def receipt(self, request_id: str) -> Receipt: ...
    async def close(self) -> None: ...
