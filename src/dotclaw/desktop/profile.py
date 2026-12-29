"""桌面连接的边界校验及 Windows 用户级保护。"""

from __future__ import annotations

import hashlib
import secrets
import sys
from enum import StrEnum
from pathlib import Path
from typing import Self

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

if sys.platform == "win32":
    import pywintypes
    import win32crypt


class ConnectionMode(StrEnum):
    """本机独占业务数据，外部模式只连接既有服务。"""

    LOCAL = "local"
    EXTERNAL = "external"


class ProfileError(ValueError):
    """可直接展示给用户、不含地址或密钥的错误。"""


class Settings(BaseModel):
    """可以回显的连接参数，不包含令牌。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    mode: ConnectionMode
    endpoint: str
    model: str = Field(default="", max_length=200)
    vision: bool = False
    transcription: str = Field(default="", max_length=200)
    embedding: str = Field(default="", max_length=200)
    workspace: str = ""
    notifications: bool = False

    @field_validator("endpoint")
    @classmethod
    def valid_endpoint(cls, value: str) -> str:
        """只允许明确主机地址，避免密钥被转发到意外的服务。"""
        if any(c in value for c in "\\?#") or any(c.isspace() for c in value):
            raise ValueError("地址不能包含空格、查询参数或片段")
        try:
            url = httpx.URL(value)
        except httpx.InvalidURL as error:
            raise ValueError("地址无效") from error
        if not url.host or url.userinfo or url.scheme not in {"http", "https"}:
            raise ValueError("请输入不含登录信息的 HTTP(S) 地址")
        if url.scheme == "http" and url.host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("非本机服务必须使用 HTTPS")
        return str(url).rstrip("/")

    @model_validator(mode="after")
    def valid_target(self) -> Self:
        if self.mode == ConnectionMode.LOCAL:
            if not self.model.strip():
                raise ValueError("请填写聊天模型名称")
        elif httpx.URL(self.endpoint).path != "/":
            raise ValueError("请填写服务根地址，不要附加路径")
        return self


class Connection(Settings):
    """来自内置页面的创建或修改请求，复用凭据只允许原始地址。"""

    secret: SecretStr = SecretStr("")
    reuseSecret: bool = False


class Profile(BaseModel):
    """连接实例及浏览器存储分区，只持久化加密后的完整内容。"""

    settings: Settings
    secret: str = Field(repr=False)
    scope: str
    # 分区名独立随机生成。仅在本机加密配置内核对相同服务及身份，不保留旧连接的明文令牌。
    previous_scopes: dict[str, tuple[str, str]] = Field(default_factory=dict, repr=False)

    @classmethod
    def configure(cls, request: Connection, previous: Self | None) -> Self:
        settings = Settings(**request.model_dump(exclude={"secret", "reuseSecret"}))
        same = previous is not None and (
            settings.mode, settings.endpoint
        ) == (previous.settings.mode, previous.settings.endpoint)
        secret = request.secret.get_secret_value().strip()
        if request.reuseSecret:
            if not same or previous is None:
                raise ProfileError("连接地址已变化，请重新填写密钥。")
            secret = previous.secret
        if not secret.isascii() or any(c.isspace() or not c.isprintable() for c in secret):
            raise ProfileError("密钥包含无效字符。")
        if not secret and httpx.URL(settings.endpoint).host not in {"127.0.0.1", "localhost", "::1"}:
            raise ProfileError("非本机服务需要填写密钥或访问令牌。")
        scopes = dict(previous.previous_scopes) if previous else {}
        if previous and previous.settings.mode == ConnectionMode.EXTERNAL:
            scopes[previous.scope] = (previous.settings.endpoint, hashlib.sha256(previous.secret.encode()).hexdigest())
        if settings.mode == ConnectionMode.LOCAL:
            scope = "local"
        else:
            identity = (settings.endpoint, hashlib.sha256(secret.encode()).hexdigest())
            scope = next((key for key, value in scopes.items() if value == identity), None) or secrets.token_hex(16)
            scopes.pop(scope, None)
        return cls(settings=settings, secret=secret, scope=scope, previous_scopes=scopes)

    @classmethod
    def load(cls, path: Path) -> Self | None:
        """DPAPI 用户凭据损坏时不复用旧密钥。"""
        if not path.exists():
            return None
        try:
            _, data = win32crypt.CryptUnprotectData(path.read_bytes(), None, None, None, 1)
            return cls.model_validate_json(data)
        except (pywintypes.error, ValueError) as error:
            raise ProfileError("当前 Windows 用户无法读取保存的配置，请重新填写。") from error

    def save(self, path: Path) -> None:
        """先写受保护的临时文件，成功后原子替换上次连接。"""
        encrypted = win32crypt.CryptProtectData(self.model_dump_json().encode(), "dotClaw", None, None, None, 1)
        temporary = path.with_suffix(".tmp")
        temporary.write_bytes(encrypted)
        temporary.replace(path)
