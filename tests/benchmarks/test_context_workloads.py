"""PR6 固定工作负载测试。"""

from benchmarks.context_workloads import compression_corpus, fixed_context_fixtures
from dotclaw.runtime.domain.context import ContextOwner


def test_fixed_fixtures_cover_each_owner_once() -> None:
    """固定夹具覆盖当前 Scope 运行的四类 Owner。"""
    assert {item.owner for item in fixed_context_fixtures()} == {
        ContextOwner.GLOBAL,
        ContextOwner.AGENT,
        ContextOwner.SCOPE,
        ContextOwner.RUN,
    }


def test_compression_corpus_keeps_latest_conversation() -> None:
    """固定语料有可压缩旧项和一条最新保留项。"""
    assert len(compression_corpus().conversations) == 3
