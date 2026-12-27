"""在本次请求可见的工具中按 BM25 排序。"""

import re
from collections import Counter
from math import log1p

_WORD = re.compile(r"[a-z0-9]+|[\u3400-\u9fff]+")
_NAME = re.compile(r"[a-z0-9_-]+(?:\.[a-z0-9_-]+)*")
_ALIASES = {
    "builtin.awareness.sources.list": "source subscription subscriptions 订阅",
    "builtin.awareness.attention.list": "watch watchlist focus",
    "builtin.assistant.tasks.get": "任务详情 查看提醒",
}


def _terms(text: str) -> list[str]:
    """英文按标识符分隔符切分，中文取相邻双字。"""
    words = _WORD.findall(text.casefold())
    terms = []
    for word in words:
        if word.isascii() or len(word) == 1:
            terms.append(word)
        else:
            terms.extend(word[i:i + 2] for i in range(len(word) - 1))
    return terms


def _hints(schema: dict) -> list[str]:
    """只索引参数名和说明，跳过默认值及示例等数据。"""
    hints = [schema.get("description", "")]
    for name, field in schema.get("properties", {}).items():
        hints.append(name)
        if isinstance(field, dict):
            hints.extend(_hints(field))
    for key in ("anyOf", "oneOf", "allOf"):
        for option in schema.get(key, []):
            if isinstance(option, dict):
                hints.extend(_hints(option))
    if isinstance(schema.get("items"), dict):
        hints.extend(_hints(schema["items"]))
    return hints


def rank_tools(query: str, descriptions: dict[str, str], parameters: dict[str, dict]) -> list[str]:
    """只用已过滤的候选计算词频、文档频率和平均长度。"""
    if not query.strip() or not descriptions:
        return sorted(descriptions)
    exact = set(_NAME.findall(query.casefold()))
    terms = sorted(set(_terms(query)))
    documents = {}
    frequency = Counter()
    for name, description in descriptions.items():
        fields = [name, description, _ALIASES.get(name, ""), *_hints(parameters.get(name, {}))]
        counts = Counter(_terms(" ".join(fields)))
        documents[name] = counts
        frequency.update(counts.keys())

    size = len(documents)
    average = sum(doc.total() for doc in documents.values()) / size
    if not average:
        return sorted(name for name in documents if name.casefold() in exact)
    weights = {term: log1p((size - frequency[term] + 0.5) / (frequency[term] + 0.5)) for term in terms}
    ranked = []
    for name, counts in documents.items():
        # BM25 常用参数 k1=1.2、b=0.75。
        norm = 1.2 * (0.25 + 0.75 * counts.total() / average)
        score = sum(weight * 2.2 * counts[t] / (counts[t] + norm) for t, weight in weights.items() if t in counts)
        matched = name.casefold() in exact
        if matched or score:
            ranked.append((not matched, -score, name))
    return [name for _, _, name in sorted(ranked)]
