"""运行库返回的受控工具证据，引用本身不赋予访问权限。"""

from __future__ import annotations

import json
from dataclasses import dataclass

from ..runtime.domain.facts import JSONMap

READ_RESULT = "builtin.results.read"
RESULT_TOOLS = (READ_RESULT, "builtin.results.search")
DIRECTORY_TOOLS = ("builtin.files.list_directory", "builtin.files.find", "builtin.files.search")


@dataclass(frozen=True)
class StoredResult:
    """仅在执行器校验原始调用资源时使用，参数不作为结果正文回传。"""

    name: str
    arguments: JSONMap
    status: str
    output: str
    workspace_root: str | None
    redacted: bool = False
    policy_root: str | None = None
    denied_paths: tuple[str, ...] = ()
    operation_keys: tuple[str, ...] = ()

    def text_for_write(self) -> str:
        if self.status != "completed":
            raise ValueError("只能引用已成功完成的结果写入文件")
        if self.name.startswith("builtin.browser."):
            raise ValueError("浏览器快照仅限原运行分段读取或搜索，不能引用写入文件")
        if self.redacted:
            raise ValueError("结果含已隐藏的敏感字段，不能作为完整内容直接写入")
        if self.name == "builtin.web.read":
            page = json.loads(self.output)
            if page["truncated"]:
                raise ValueError("网页正文未取全，不能作为完整内容写入")
            return page["text"]
        return self.output
