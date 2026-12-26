"""只有随应用分发的目录可以声明端点、可执行文件和可调用工具。"""

from dataclasses import dataclass
from typing import Literal


class ConnectorError(Exception):
    """可以在设置页展示的固定诊断，不含服务原文和认证材料。"""


@dataclass(frozen=True)
class Field:
    """用户需要提供的连接参数，不接受浏览器自定义字段。"""

    key: str
    label: str
    secret: bool = False
    required: bool = True
    hint: str = ""


@dataclass(frozen=True)
class Spec:
    """内置服务的发行契约。工具名使用上游原名，禁止通配。"""

    id: str
    name: str
    category: str
    description: str
    kind: Literal["remote", "npm", "uv", "native"]
    fields: tuple[Field, ...] = ()
    reads: tuple[str, ...] = ()
    writes: tuple[str, ...] = ()
    url: str = ""
    headers: tuple[tuple[str, str], ...] = ()
    package: str = ""
    command: str = ""
    args: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = ()
    watch: str = ""
    help_url: str = ""
