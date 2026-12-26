"""将授权工具的一页结构化结果裁剪为可存储证据。"""

from dataclasses import dataclass
from datetime import UTC, datetime
import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from .reader import GrantBinding, SourceReadError


type Key = Annotated[str, Field(min_length=1)]
type FieldPath = list[Key]
type Position = str | int


class _Template(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _SinglePage(_Template):
    kind: Literal["none"]


class _TokenPage(_Template):
    kind: Literal["token"]
    arg: Key
    next: FieldPath


class _NumberPage(_Template):
    kind: Literal["number"]
    arg: Key
    current: FieldPath | None = None
    has_more: FieldPath | None = None
    page_size: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def one_boundary(self):
        if (self.has_more is None) == (self.page_size is None):
            raise ValueError("数字分页需要且仅允许 has_more 或 page_size 之一")
        return self


class _Snapshot(_Template):
    kind: Literal["snapshot"]


class _Cursor(_Template):
    kind: Literal["cursor"]
    arg: Key
    next: FieldPath


class SourceConfig(_Template):
    grant_id: Key
    tool: Key
    fixed_args: dict[str, JsonValue] = Field(default_factory=dict)
    interval_seconds: int = Field(gt=0)
    items: FieldPath
    id: FieldPath
    revision: FieldPath
    fields: dict[Literal["title", "text", "occurred_at", "url"], FieldPath]
    exclude_if_present: FieldPath | None = None
    page: _SinglePage | _TokenPage | _NumberPage = Field(discriminator="kind")
    sync: _Snapshot | _Cursor = Field(discriminator="kind")

    @model_validator(mode="after")
    def validate_paths(self):
        if not {"title", "text"}.intersection(self.fields):
            raise ValueError("必须选择标题或正文")
        if not all(self.item_paths()):
            raise ValueError("条目映射必须选择授权字段")
        args = [part.arg for part in (self.page, self.sync) if isinstance(part, (_TokenPage, _NumberPage, _Cursor))]
        if len(set(args)) != len(args) or set(args).intersection(self.fixed_args):
            raise ValueError("分页、同步与固定参数不能重叠")
        return self

    def item_paths(self) -> list[FieldPath]:
        paths = [self.id, self.revision, *self.fields.values()]
        if self.exclude_if_present is not None:
            paths.append(self.exclude_if_present)
        return paths


@dataclass(frozen=True)
class SourceItem:
    item_key: Position
    revision: Position
    fields: dict[str, str]


@dataclass(frozen=True)
class SourcePage:
    items: tuple[SourceItem, ...]
    next_page: Position | None
    next_sync: Position | None
    raw_count: int


def validate_binding(config: SourceConfig, binding: GrantBinding) -> None:
    grant = binding.grant
    if (config.grant_id != grant.id or config.tool != binding.tool
            or json.dumps(config.fixed_args, sort_keys=True) != json.dumps(grant.fixed_args, sort_keys=True)
            or (config.page.kind != "none" and config.page.arg != grant.page_arg)
            or (config.sync.kind == "cursor" and config.sync.arg != grant.sync_arg)
            or any(path[0] not in grant.allowed_item_fields for path in config.item_paths())):
        raise SourceReadError("grant_mismatch")
    if binding.github_issues and (
        config.items != ["issues"] or config.id != ["number"] or config.revision != ["updated_at"]
        or config.fields != {"title": ["title"], "text": ["state"]} or config.exclude_if_present is not None
        or config.page.kind != "token" or config.page.next != ["pageInfo", "endCursor"]
        or config.sync.kind != "snapshot"
    ):
        raise SourceReadError("grant_mismatch")


_MISSING = object()


def _value(data: object, path: FieldPath, *, optional: bool = False) -> object:
    for key in path:
        if not isinstance(data, dict):
            raise SourceReadError("invalid_structure")
        if key not in data:
            if optional:
                return _MISSING
            raise SourceReadError("missing_field")
        data = data[key]
    return data


def _position(value: object) -> Position:
    if type(value) is int or (isinstance(value, str) and value.strip()):
        return value
    raise SourceReadError("invalid_identifier")


def parse_page(config: SourceConfig, binding: GrantBinding, payload: dict, *,
               page_position: Position | None = None) -> SourcePage:
    validate_binding(config, binding)
    raw = _value(payload, config.items)
    if not isinstance(raw, list):
        raise SourceReadError("invalid_items")
    if len(raw) > 5000:
        raise SourceReadError("collection_limit")
    items = []
    for entry in raw:
        if config.exclude_if_present is not None and _value(entry, config.exclude_if_present, optional=True) is not _MISSING:
            continue
        key = _position(_value(entry, config.id))
        revision = _position(_value(entry, config.revision))
        fields = {}
        for name, path in config.fields.items():
            value = _value(entry, path, optional=True)
            if value is _MISSING or value is None:
                continue
            if not isinstance(value, str):
                raise SourceReadError("invalid_field")
            if name == "occurred_at":
                try:
                    occurred = datetime.fromisoformat(value)
                except ValueError:
                    raise SourceReadError("invalid_time") from None
                if occurred.tzinfo is None:
                    raise SourceReadError("invalid_time")
                value = occurred.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
            fields[name] = value
        if not any(fields.get(name, "").strip() for name in ("title", "text")):
            raise SourceReadError("missing_content")
        items.append(SourceItem(key, revision, fields))

    page = config.page
    next_page = None
    if binding.github_issues:
        total = _value(payload, ["totalCount"])
        more = _value(payload, ["pageInfo", "hasNextPage"])
        if type(total) is not int or total < 0 or type(more) is not bool:
            raise SourceReadError("invalid_boundary")
        if total > 5000:
            raise SourceReadError("collection_limit")
        if (not items and (more or page_position is not None)
                or len(items) > config.fixed_args.get("perPage", 100)
                or len(items) > total or (more and len(items) == total)
                or (page_position is None and not more and len(items) != total)):
            raise SourceReadError("invalid_boundary")
        for item in items:
            if type(item.item_key) is not int or item.item_key <= 0 or not isinstance(item.revision, str):
                raise SourceReadError("invalid_identifier")
            if not all(item.fields.get(key, "").strip() for key in ("title", "text")):
                raise SourceReadError("missing_content")
        if len({item.item_key for item in items}) != len(items):
            raise SourceReadError("invalid_boundary")
        # 末页也可能携带游标，只有明确存在下一页才使用它。
        if more:
            token = _value(payload, page.next)
            if not isinstance(token, str) or not token.strip():
                raise SourceReadError("invalid_boundary")
            next_page = token
    elif page.kind == "token":
        token = _value(payload, page.next)
        if token is not None and token != "":
            next_page = _position(token)
    elif page.kind == "number":
        current = 1 if page_position is None else page_position
        if type(current) is not int or current < 1:
            raise SourceReadError("invalid_page")
        if page.current is not None and _position(_value(payload, page.current)) != current:
            raise SourceReadError("invalid_page")
        if page.has_more is not None:
            more = _value(payload, page.has_more)
            if not isinstance(more, bool):
                raise SourceReadError("invalid_boundary")
        elif page.page_size is not None:
            if len(raw) > page.page_size:
                raise SourceReadError("invalid_boundary")
            more = len(raw) == page.page_size
        else:
            raise SourceReadError("invalid_boundary")
        if more:
            next_page = current + 1
    next_sync = None
    if next_page is None and config.sync.kind == "cursor":
        next_sync = _position(_value(payload, config.sync.next))
    return SourcePage(tuple(items), next_page, next_sync, len(raw))
