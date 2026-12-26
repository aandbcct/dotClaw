"""一个宿主的单设备绑定。配对申请只活在当前进程，凭证只保留摘要。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import secrets
import sqlite3
from uuid import uuid4

import segno


class MobileError(Exception):
    """可安全返回给手机或本机管理页的错误。"""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class Device:
    """请求入场时捕获的绑定，撤销和停用会唤醒正在等待的观察者。"""

    id: str
    label: str
    digest: bytes = field(repr=False)
    closed: asyncio.Event = field(default_factory=asyncio.Event, compare=False, repr=False)


@dataclass
class Invitation:
    """待本机确认的单次申请，后来的扫码者不能换掉首位申请人。"""

    id: str
    token: str = field(repr=False)
    expires_at: datetime
    code: str = field(repr=False)
    applicant: Device | None = None


class Devices:
    """本机持久化状态只由移动入口维护。所有状态转换在宿主事件循环内同步完成。"""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.path = directory / "mobile.sqlite3"
        self.host_id = str(uuid4())
        self.pin: str | None = None
        self.address: str | None = None
        self.active: Device | None = None
        self.generation = 0
        self.invitation: Invitation | None = None
        self._revoked: set[bytes] = set()
        self._db: sqlite3.Connection | None = None

    def load(self) -> None:
        """无配置的宿主不创建库。已有库缺失身份时必须停止监听。"""
        if not self.path.exists():
            return
        self._db = sqlite3.connect(self.path)
        row = self._db.execute("SELECT host_id, pin, address FROM host WHERE id=1").fetchone()
        if not row or not row[0] or not row[1]:
            raise ValueError("移动主机身份缺失")
        self.host_id, self.pin, self.address = row
        for item, label, digest, revoked in self._db.execute("SELECT id, label, digest, revoked_at FROM devices"):
            if revoked is None:
                self.active = Device(item, label, digest)
            else:
                self._revoked.add(digest)

    def configure(self, pin: str, address: str | None) -> None:
        """仅保存已成功启动的地址，停用保留原绑定。"""
        if self._db is None:
            self._db = sqlite3.connect(self.path)
            self._db.executescript("""
                CREATE TABLE host(id INTEGER PRIMARY KEY CHECK(id=1), host_id TEXT NOT NULL,
                    pin TEXT NOT NULL, address TEXT);
                CREATE TABLE devices(id TEXT PRIMARY KEY, label TEXT NOT NULL, digest BLOB UNIQUE NOT NULL,
                    bound_at TEXT NOT NULL, revoked_at TEXT);
                CREATE UNIQUE INDEX single_active ON devices((1)) WHERE revoked_at IS NULL;
            """)
        with self._db:
            self._db.execute("""INSERT INTO host VALUES(1,?,?,?)
                ON CONFLICT(id) DO UPDATE SET address=excluded.address""", (self.host_id, pin, address))
        self.pin, self.address = pin, address

    def close(self) -> None:
        self.invalidate()
        if self._db is not None:
            self._db.close()
            self._db = None

    def invalidate(self) -> None:
        """旧请求即使在很快重启之后返回，也不属于新的一代连接。"""
        self.generation += 1
        self.invitation = None
        if self.active:
            self.active.closed.set()
            self.active = Device(self.active.id, self.active.label, self.active.digest)

    def invite(self, url: str) -> dict:
        if self.active:
            raise MobileError(409, "already_bound", "请先撤销原设备")
        invitation = Invitation(str(uuid4()), secrets.token_urlsafe(32),
                                datetime.now(UTC) + timedelta(minutes=5), f"{secrets.randbelow(1000000):06d}")
        self.invitation = invitation
        data = json.dumps({"api_version": 1, "host_id": self.host_id, "url": url, "spki_sha256": self.pin,
                           "invite": invitation.token, "expires_at": invitation.expires_at.isoformat()},
                          separators=(",", ":"))
        return {"id": invitation.id, "expires_at": invitation.expires_at.isoformat(),
                "qr": segno.make_qr(data, error="m").png_data_uri(scale=6), "payload": data}

    def pending(self) -> Invitation | None:
        if self.invitation and datetime.now(UTC) >= self.invitation.expires_at:
            self.invitation = None
        return self.invitation

    def apply(self, token: str, label: str, credential: str) -> dict:
        invite = self.pending()
        if not invite or not secrets.compare_digest(invite.token, token) or self.active:
            raise MobileError(401, "invalid_invite", "邀请无效，请重新扫码")
        digest = sha256(credential.encode()).digest()
        if digest in self._revoked:
            raise MobileError(401, "device_revoked", "设备凭证已撤销")
        if invite.applicant is None:
            invite.applicant = Device(str(uuid4()), label, digest)
        elif not secrets.compare_digest(invite.applicant.digest, digest):
            raise MobileError(409, "invite_taken", "已有设备申请，需在电脑取消后重新扫码")
        return self.status(credential)

    def check_invite(self, invite_id: str) -> Invitation:
        invite = self.pending()
        if not invite or invite.id != invite_id:
            raise MobileError(409, "invite_expired", "邀请已过期或取消")
        return invite

    def confirm(self, invite_id: str, device_id: str) -> None:
        invite = self.check_invite(invite_id)
        device = invite.applicant
        if not device or device.id != device_id or self.active:
            raise MobileError(409, "wrong_device", "申请已变化，请重新核对")
        assert self._db is not None
        with self._db:
            self._db.execute("INSERT INTO devices VALUES(?,?,?,?,NULL)",
                             (device.id, device.label, device.digest, datetime.now(UTC).isoformat()))
        self.invitation = None
        self.active = device

    def revoke(self, device_id: str) -> None:
        device = self.active
        if not device or device.id != device_id:
            raise MobileError(404, "not_found", "设备未绑定")
        assert self._db is not None
        with self._db:
            self._db.execute("UPDATE devices SET revoked_at=?,label='' WHERE id=?",
                             (datetime.now(UTC).isoformat(), device.id))
        self._revoked.add(device.digest)
        device.closed.set()
        self.active = None

    def require_open(self, device: Device) -> None:
        """停用只使旧连接失效，只有已成功撤销的绑定才允许手机清除本地资料。"""
        if device.closed.is_set():
            if device.digest in self._revoked:
                raise MobileError(401, "device_revoked", "本机已撤销设备")
            raise MobileError(503, "unavailable", "本机已停用移动访问")

    def authenticate(self, credential: str) -> Device:
        digest = sha256(credential.encode()).digest()
        if self.active and secrets.compare_digest(self.active.digest, digest):
            return self.active
        if digest in self._revoked:
            raise MobileError(401, "device_revoked", "本机已撤销设备")
        raise MobileError(401, "invalid_credential", "请核对设备授权")

    def status(self, credential: str) -> dict:
        invite = self.pending()
        if invite and invite.applicant and secrets.compare_digest(
                invite.applicant.digest, sha256(credential.encode()).digest()):
            return {"status": "pending", "host_id": self.host_id,
                    "device_id": invite.applicant.id, "code": invite.code}
        device = self.authenticate(credential)
        return {"status": "active", "host_id": self.host_id, "device_id": device.id, "code": None}
