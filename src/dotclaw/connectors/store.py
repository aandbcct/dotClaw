"""宿主本机连接记录。密钥与可执行文件均不进入模型能读写的项目目录。"""

import ctypes
from ctypes import wintypes
from hashlib import sha256
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .contracts import ConnectorError


class PagePermission(BaseModel):
    """只允许当前网页按明确意向读取一次，主题仅在本机匹配。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    version: str = Field(default_factory=lambda: uuid4().hex)
    since: str
    subject: str = Field(min_length=2, max_length=40)
    url: str


class Installation(BaseModel):
    """绑定版本用于隔离旧的工具快照、试读和累计证据。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)
    binding: str = Field(default_factory=lambda: uuid4().hex[:16], pattern="^[a-f0-9]{16}$")
    values: dict[str, str] = Field(repr=False)
    write_enabled: bool
    disabled_tools: tuple[str, ...] = ()
    enabled: bool = True
    source_id: str | None = None
    exploration: PagePermission | None = None
    # 记录授权时的发行包名称，运行版本只由安装器的原子切换记录决定。
    version: str = ""


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def _protect(data: bytes, *, decrypt: bool) -> bytes:
    """使用当前 Windows 账户的 DPAPI，禁止弹出凭据界面。"""
    buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    source, target = _Blob(len(data), buffer), _Blob()
    api = ctypes.windll.crypt32
    transform = api.CryptUnprotectData if decrypt else api.CryptProtectData
    if not transform(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise ConnectorError("当前系统账户无法访问连接授权，请重新授权")
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        ctypes.windll.kernel32.LocalFree(target.data)


class Store:
    """每个业务库使用独立目录，每个服务独立原子替换。"""

    def __init__(self, database: Path):
        identity = sha256(os.path.normcase(str(database.resolve())).encode()).hexdigest()[:24]
        home = Path(os.environ["LOCALAPPDATA"]) if sys.platform == "win32" else Path.home() / ".local/share"
        self.root = home / "dotClaw" / "connectors" / identity

    def load(self, key: str) -> Installation | None:
        try:
            raw = (self.root / f"{key}.bin").read_bytes()
        except FileNotFoundError:
            return None
        if sys.platform == "win32":
            raw = _protect(raw, decrypt=True)
        try:
            return Installation.model_validate_json(raw)
        except ValidationError:
            raise ConnectorError("本机连接记录损坏，请重新授权") from None

    def save(self, key: str, item: Installation) -> None:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        data = item.model_dump_json().encode()
        if sys.platform == "win32":
            data = _protect(data, decrypt=False)
        with NamedTemporaryFile(dir=self.root, delete=False) as out:
            path = Path(out.name)
            try:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            except OSError:
                out.close()
                path.unlink(missing_ok=True)
                raise
        try:
            path.replace(self.root / f"{key}.bin")
        finally:
            path.unlink(missing_ok=True)

    def remove(self, key: str) -> None:
        (self.root / f"{key}.bin").unlink(missing_ok=True)
