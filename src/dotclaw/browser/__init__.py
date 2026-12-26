"""仅在包内动态页面上筛选结果。"""

import json
from pathlib import Path
import subprocess


def collect_results(keyword: str) -> list[dict[str, str | int]]:
    """按链接保留前两页首次出现的标题和页码。"""
    if not isinstance(keyword, str):
        raise TypeError("筛选词必须是字符串")
    keyword = keyword.strip()
    if not keyword or "\n" in keyword or "\r" in keyword:
        raise ValueError("筛选词必须是非空单行文本")

    result = subprocess.run(
        ["node", str(Path(__file__).with_name("collect.mjs"))],
        input=json.dumps(keyword, ensure_ascii=False),
        encoding="utf-8",
        stdout=subprocess.PIPE,
        check=True,
        shell=False,
    )
    return json.loads(result.stdout)
