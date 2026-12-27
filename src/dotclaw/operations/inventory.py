"""依据安装配置枚举本机维护资源。离线入口不读取 .env，不展开环境变量。"""

from __future__ import annotations

import hashlib
import json
import ntpath
import os
import stat
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import BinaryIO

import yaml

from .. import __version__ as PROGRAM
from ..config.settings import Config, _ConfigLoader, _parse_router_config, _raw_to_config
from ..connectors.store import Store
from .durability import ensure_directory, publish, sync_directory

SIDECARS = ("-wal", "-shm", "-journal")
USAGE_SUFFIX = ".operations.sqlite3"
PRICES = "operations-prices.json"
EXTERNAL = ("credentials", "connector_grants", "desktop_profile", "browser_sessions",
            "shared_memory", "remote_services", "evaluation", "derived_indexes", "logs")
# 回执与切换日志放在固定安装位置，不随业务目录移动。
CONTROL_SUFFIX = ".maintenance"
OWNER_SUFFIX = ".dotclaw-owner"


class MaintenanceError(RuntimeError):
    """调用方只显示固定原因码，不显示底层路径、内容或凭据。"""


def digest(path: Path) -> str:
    """计算文件摘要，不将原文件读入内存。"""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fingerprint(value: dict | list) -> str:
    """将清单及身份比较固定为与字段顺序无关的摘要。"""
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def trusted_path(path: Path) -> Path:
    """检查所有既有父级。解析前拒绝链接，避免越界后再对目标做检查。"""
    path = Path(os.path.abspath(path))
    for part in (*reversed(path.parents), path):
        try:
            entry = part.lstat()
        except FileNotFoundError:
            break
        if stat.S_ISLNK(entry.st_mode) or getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise MaintenanceError("redirected_path")
    return path


def member(name: str) -> PurePosixPath:
    """清单只能使用规范、可跨 Windows 和 POSIX 还原的相对文件名。"""
    rel = PurePosixPath(name)
    if (not name or not rel.parts or rel.is_absolute() or str(rel) != name
            or "\\" in name or ":" in name or "\0" in name or PureWindowsPath(name).drive
            or any(p == ".." or p.endswith((" ", ".")) or ntpath.isreserved(p)
                   for p in rel.parts)):
        raise MaintenanceError("invalid_member")
    return rel


def checked_files(path: Path) -> Iterator[Path]:
    """显式遍历以传播权限和读错误。禁止特殊文件与路径重定向。"""
    for entry in sorted(path.iterdir()):
        trusted_path(entry)
        if entry.is_dir():
            yield from checked_files(entry)
        elif entry.is_file():
            yield entry
        else:
            raise MaintenanceError("special_file")


def group(path: Path) -> tuple[Path, ...]:
    """主库与所有可能的日志必须同时保全。"""
    return (path, *(Path(str(path) + suffix) for suffix in SIDECARS))


def control(database: Path) -> Path:
    """按实际数据库路径定位固定的安装级回执目录。"""
    return trusted_path(database.with_name(database.name + CONTROL_SUFFIX))


def verify_owner(database: Path, handle: BinaryIO) -> None:
    """内部调用只接受 W 为同一个库持有的未关闭句柄。"""
    checked_database(database)
    lock = trusted_path(database.with_name(database.name + ".host.lock"))
    if handle.closed or not os.path.samestat(lock.stat(), os.fstat(handle.fileno())):
        raise MaintenanceError("not_storage_owner")


def require_idle(database: Path) -> None:
    """所有写入口必须先排除未完成切换，不能靠检查运行根是否存在判断。"""
    if trusted_path(control(database) / "switch.json").exists():
        raise MaintenanceError("switch_interrupted")


def _owner_record(root: Path) -> Path:
    # 主库及其日志、宿主锁共用一个不可替换的归属，防止用另一个库的伴随文件名注册。
    name = root.name
    for suffix in (*SIDECARS, ".host.lock"):
        if name.lower().endswith(suffix):
            name = name[:-len(suffix)]
            break
    return trusted_path(root.with_name("." + name + OWNER_SUFFIX))


def _check_ancestors(roots: list[Path]) -> None:
    for parent in {p for root in roots for p in root.parents if p.name}:
        if _owner_record(parent).exists():
            raise MaintenanceError("shared_resource")


def checked_database(database: Path) -> Path:
    """W 建父目录前排除已登记的受管树。根已被故障切换移走时同样拒绝。"""
    database = trusted_path(database)
    _check_ancestors([database])
    if database.name.lower().endswith((*SIDECARS, ".host.lock", OWNER_SUFFIX, CONTROL_SUFFIX, USAGE_SUFFIX)):
        raise MaintenanceError("reserved_database_name")
    marker = _owner_record(database)
    if marker.exists() and marker.read_bytes() != fingerprint([os.path.normcase(str(database)), "business"]).encode():
        raise MaintenanceError("shared_resource")
    return database


def _claim(path: Path, value: bytes) -> bool:
    """先写完整的固定归属，再以不可替换的方式登记。它不承担互斥，互斥仍由宿主锁负责。"""
    ensure_directory(path.parent)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        except OSError:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        if os.name == "nt":
            publish(temp, path)
        else:
            os.link(temp, path)
            sync_directory(path.parent)
    except FileExistsError as error:
        if path.read_bytes() != value:
            raise MaintenanceError("shared_resource") from error
        return False
    finally:
        temp.unlink(missing_ok=True)
    return True


def reserve_resources(database: Path, resources: dict[str, Path], *, check_only: bool = False,
                      release: ExitStack | None = None) -> None:
    """同库锁内先登记、再复查祖先和子树。并发的父子首次登记不得同时放行。"""
    roots = list(resources.values())
    if any(root.name.lower().endswith(OWNER_SUFFIX) or (root.is_file() and root.stat().st_nlink > 1)
           for root in roots):
        raise MaintenanceError("shared_resource")
    records = {_owner_record(root): fingerprint([os.path.normcase(str(database)), role]).encode()
               for role, root in resources.items()}
    if len(records) != len(roots):
        raise MaintenanceError("overlapping_roots")

    def inspect(*, registered: bool = False) -> None:
        _check_ancestors(roots)
        for record, value in records.items():
            if (registered or record.exists()) and record.read_bytes() != value:
                raise MaintenanceError("shared_resource")
        for root in roots:
            if root.is_dir() and any(item.name.lower().endswith((OWNER_SUFFIX, ".host.lock"))
                                     for item in checked_files(root)):
                raise MaintenanceError("shared_resource")

    inspect()
    if check_only:
        return
    with ExitStack() as undo:
        for path, value in sorted(records.items()):
            if not path.exists():
                _check_ancestors([path])
                if _claim(path, value):
                    undo.callback(path.unlink)
        inspect(registered=True)
        reservations = undo.pop_all()
        if release is not None:
            release.callback(reservations.close)


@dataclass(frozen=True)
class Installation:
    """映射来自当前进程的可信配置，备份清单永远不能指定激活目的地。"""

    root: Path
    database: Path
    sessions: Path
    runtime: Path
    jobs: Path
    skills: tuple[Path, ...]
    config_path: Path | None
    timezone: str
    log_file: Path
    knowledge: Path
    embedding_dimensions: int
    binding: str = ""

    @classmethod
    def from_config(cls, config: Config, root: Path, config_path: Path | None = None,
                    *, binding: str = "") -> Installation:
        """与宿主使用同一组配置项。桌面可提供独立的非秘密绑定标识。"""
        root = trusted_path(root)

        def locate(raw: str) -> Path:
            if not isinstance(raw, str) or not raw.strip() or "\x00" in raw or "$" + "{" in raw:
                raise MaintenanceError("unresolved_location")
            return trusted_path(root / Path(raw))

        dirs = config.skills.directory
        skills = [locate(value) for value in ([dirs] if isinstance(dirs, str) else dirs)]
        knowledge = trusted_path(root / "skills" / "knowledge")
        if not any(knowledge.is_relative_to(path) for path in skills):
            skills.append(knowledge)
        # 多个技能根存在包含关系时仅保留外层，避免重复打包。
        unique = tuple(p for p in dict.fromkeys(skills) if not any(
            p != q and p.is_relative_to(q) for q in skills))
        db = locate(config.personal_tasks.database_path)
        sessions, runtime = locate(config.session.directory), locate(config.runtime.directory)
        jobs = trusted_path(locate(config.background.workspace_root) / "jobs")
        config_path = config_path or root / "config.yaml"
        result = cls(root, db, sessions, runtime, jobs, unique, None if binding == "desktop" else trusted_path(config_path),
                     config.personal_tasks.timezone, locate(str(Path(config.debug.log_file).expanduser())),
                     locate(config.knowledge.db_path), config.knowledge.embedding_dimensions, binding)
        result.check_layout()
        return result

    @classmethod
    def read(cls, path: Path, *, desktop_root: Path | None = None) -> Installation:
        """配置缺失或结构错误必须失败。这里不能调用会加载 .env 的 load_config。"""
        path = trusted_path(path)
        if not path.is_file():
            raise MaintenanceError("config_missing")
        try:
            raw = yaml.load(path.read_text(encoding="utf-8"), Loader=_ConfigLoader)
            if not isinstance(raw, dict):
                raise MaintenanceError("config_invalid")
            if desktop_root is not None:
                root = trusted_path(desktop_root)
                workspace = Path(trusted_path(root / "workspace.txt").read_text(encoding="utf-8"))
                if not workspace.is_absolute() or root.is_relative_to(workspace) or (
                        workspace.is_relative_to(root) and workspace != root / "workspace"):
                    raise MaintenanceError("workspace_binding")
                # 与 W 的 start_local 使用同一份资源模板和非秘密工作区绑定。
                raw.pop("llm", None)
                raw["session"]["directory"] = str(root / "data/sessions")
                raw["background"] = {"workspace_root": str(trusted_path(workspace) / "dotclaw-background")}
                raw["tools"]["policy"]["workspace_root"] = str(workspace)
            config = _raw_to_config(raw)
        except (yaml.YAMLError, ValueError, AttributeError, KeyError, TypeError, UnicodeError) as error:
            raise MaintenanceError("config_invalid") from error
        if desktop_root is not None:
            return cls.from_config(config, root, binding="desktop")
        return cls.from_config(config, path.parent, path)

    @property
    def usage(self) -> Path:
        return trusted_path(Path(str(self.database) + USAGE_SUFFIX))

    @property
    def state(self) -> Path:
        return control(self.database)

    @property
    def mutable(self) -> dict[str, Path]:
        """仅这些独占的逻辑资源允许整体替换。"""
        return {"business": self.database, "usage": self.usage, "sessions": self.sessions,
                "assistant_media": self.root / "data/assistant-media/media.sqlite3",
                "runtime": self.runtime, "jobs": self.jobs, "web": self.root / "data/web-settings.json"}

    @property
    def reference(self) -> dict[str, Path]:
        """配置、角色和可执行技能随包保全，绝不从备份自动恢复权限。"""
        return {"cards": self.root / ".dotclaw/agentConfig", "prices": self.root / PRICES,
                **{f"skills_{i}": path for i, path in enumerate(self.skills)}}

    @property
    def identity(self) -> str:
        return fingerprint({key: os.path.normcase(str(path)) for key, path in self.mutable.items()})

    def check_layout(self, *outside: Path) -> None:
        """拒绝共享受管目录、嵌套备份及指向配置、凭据或锁的资源别名。"""
        roots = [*self.mutable.values(), *self.reference.values(), self.state, self.knowledge,
                 trusted_path(Store(self.database).root.parent),
                 *(trusted_path(path) for path in outside)]
        if self.config_path:
            roots.append(self.config_path)
        for index, path in enumerate(roots):
            trusted_path(path)
            if self.root.is_relative_to(path) or any(
                path.is_relative_to(other) or other.is_relative_to(path) for other in roots[:index]
            ):
                raise MaintenanceError("overlapping_roots")
        if (self.log_file in roots or any(self.log_file.is_relative_to(path) for path in outside)
                or any(path.is_relative_to(self.log_file) for path in roots)):
            raise MaintenanceError("overlapping_roots")
        for db in (self.database, self.usage, self.mutable["assistant_media"], self.knowledge):
            if any(trusted_path(p) in [*roots, self.log_file] for p in group(db)[1:]):
                raise MaintenanceError("overlapping_roots")

    def claim_resources(self, owner: BinaryIO, *, check_only: bool = False) -> None:
        """不同业务库不能共用可写根。归属留在树外，切换移走原根后仍可识别。"""
        verify_owner(self.database, owner)
        self.check_layout()
        # 日志和派生索引也会写文件，只登记边界，不将内容纳入备份或切换。
        writes = {**self.mutable, "control": self.state, "knowledge": self.knowledge}
        if not any(self.log_file.is_relative_to(writes[key]) for key in ("sessions", "runtime", "jobs")):
            writes["log"] = self.log_file
        reserve_resources(self.database, writes, check_only=check_only)

    def credentials_boundary(self) -> str:
        """绑定当前安装的配置和权限。在本机比较，不将原配置或原凭据写进备份。"""
        files = [self.root / "model_router_config.yaml", self.root / "workspace.txt"]
        if self.config_path:
            files.append(self.config_path)
        # 不打开密钥文件。原安装的权限文件被替换或删除时，旧确认作废。
        metadata = []
        bindings = trusted_path(Store(self.database).root)
        protected_files = [self.root / ".env", self.root / "profile.bin", *sorted(bindings.glob("*.bin"))]
        for path in protected_files:
            protected = trusted_path(path)
            if protected.exists():
                info = protected.stat()
                metadata.append((path.name, info.st_ino, info.st_size, info.st_mtime_ns))
        return fingerprint([self.identity, self.binding, metadata, *(
            digest(p) if trusted_path(p).is_file() else None for p in files)])

    def static_routes(self) -> dict[str, tuple[str, ...]]:
        """复用正常路由的解析和静态校验。不读环境变量、不实例化客户端、不请求模型。"""
        from ..llm.circuit_breaker import CircuitBreaker
        from ..llm.model_router import ModelRouter
        from ..llm.rate_limiter import RateLimiter

        path = trusted_path(self.root / "model_router_config.yaml")
        if self.binding == "desktop" or not path.is_file():
            return {}
        try:
            routing = _parse_router_config(yaml.safe_load(path.read_text(encoding="utf-8")))
            router = ModelRouter(routing, RateLimiter({}), CircuitBreaker())
            return {name: router.models_for_purpose(name) for name in routing.purposes.keys() | {"embedding"}}
        except (ValueError, TypeError, AttributeError, KeyError, yaml.YAMLError) as error:
            raise MaintenanceError("router_invalid") from error

    def safe_config(self) -> dict:
        """只收录已知非秘密结构。密钥、认证参数、URL、命令与未知段留给原安装。"""
        settings: dict = {"timezone": self.timezone, "directories": list(self.mutable)}
        if self.config_path and self.config_path.is_file():
            raw = yaml.load(self.config_path.read_text(encoding="utf-8"), Loader=_ConfigLoader)
            if not isinstance(raw, dict):
                raise MaintenanceError("config_invalid")
            for section, fields in {
                "session": ("directory",), "runtime": ("directory",), "scheduler": ("enabled",),
                "personal_tasks": ("database_path", "timezone", "followup_enabled", "native_notifications_enabled"),
                "background": ("enabled", "workspace_root", "max_concurrent", "max_run_seconds"),
                "skills": ("directory", "enabled"), "knowledge": ("db_path",),
            }.items():
                if isinstance(raw.get(section), dict):
                    selected = {k: raw[section][k] for k in fields if k in raw[section]}
                    for key, value in selected.items():
                        if section == "skills" and key == "directory" and isinstance(value, list):
                            if all(isinstance(name, str) for name in value):
                                continue
                        if not isinstance(value, (str, bool, int)):
                            raise MaintenanceError("config_invalid")
                    settings[section] = selected
        router = trusted_path(self.root / "model_router_config.yaml")
        if router.is_file():
            raw = yaml.safe_load(router.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or any(not isinstance(raw.get(key, {}), dict)
                                                for key in ("models", "providers")):
                raise MaintenanceError("router_invalid")
            for section, fields in (("models", ("provider", "model_id")), ("providers", ("driver",))):
                settings[section] = {}
                for key, value in raw.get(section, {}).items():
                    if (not isinstance(key, str) or not isinstance(value, dict)
                            or any(field in value and not isinstance(value[field], str) for field in fields)):
                        raise MaintenanceError("router_invalid")
                    settings[section][key] = ({field: value.get(field) for field in fields}
                                              if section == "models" else value.get("driver"))
        return settings
