import json
import os
from pathlib import Path
import subprocess
from unittest.mock import patch

import pytest

import dotclaw.browser as browser


def test_keyword_is_only_stdin_data():
    keyword = 'https://example.invalid/中文?x=";alert(1)"'
    with patch("dotclaw.browser.subprocess.run") as run:
        run.return_value.stdout = "[]"
        assert browser.collect_results(keyword) == []
    run.assert_called_once_with(
        ["node", str(Path(browser.__file__).with_name("collect.mjs"))],
        input=json.dumps(keyword, ensure_ascii=False),
        encoding="utf-8",
        stdout=subprocess.PIPE,
        check=True,
        shell=False,
    )


@pytest.mark.parametrize("keyword", ["  ", "检索\n示例", "检索\r示例"])
def test_invalid_keyword_never_launches_node(keyword):
    with patch("dotclaw.browser.subprocess.run") as run:
        with pytest.raises(ValueError):
            browser.collect_results(keyword)
        run.assert_not_called()


def test_rejects_navigation_options():
    with patch("dotclaw.browser.subprocess.run") as run:
        with pytest.raises(TypeError):
            browser.collect_results({"url": "https://example.invalid/"})
        run.assert_not_called()


def test_node_failure_propagates():
    failure = subprocess.CalledProcessError(1, ["node"])
    with patch("dotclaw.browser.subprocess.run", side_effect=failure):
        with pytest.raises(subprocess.CalledProcessError):
            browser.collect_results("检索")


def test_invalid_output_is_not_an_empty_result():
    with patch("dotclaw.browser.subprocess.run") as run:
        run.return_value.stdout = "invalid"
        with pytest.raises(json.JSONDecodeError):
            browser.collect_results("检索")


real_browser = pytest.mark.skipif(
    os.environ.get("DOTCLAW_RUN_BROWSER_TESTS") != "1",
    reason="显式设置 DOTCLAW_RUN_BROWSER_TESTS=1 才启动本地浏览器",
)


@real_browser
def test_filter_keeps_first_source_and_stops_before_third_page():
    assert browser.collect_results("检索") == [
        {"title": "检索入门", "url": "https://docs.invalid/intro", "page": 1},
        {"title": "检索规则", "url": "https://docs.invalid/rules", "page": 1},
        {"title": "检索示例", "url": "https://docs.invalid/example", "page": 1},
        {"title": "检索评估", "url": "https://docs.invalid/evaluation", "page": 2},
        {"title": "检索优化", "url": "https://docs.invalid/optimization", "page": 2},
    ]


@real_browser
def test_filter_moves_late_match_to_first_and_only_page():
    assert browser.collect_results(" 附录 ") == [
        {"title": "检索附录", "url": "https://docs.invalid/appendix", "page": 1},
    ]


@real_browser
def test_no_match():
    assert browser.collect_results("没有这篇文章") == []
