"""从发行模板装配本地宿主；模板、用户数据和允许执行工具的工作区彼此分开。"""

from __future__ import annotations

import shutil
from contextlib import AsyncExitStack, ExitStack
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import yaml

from ..bootstrap.application_host import AGENT_CONFIG_DIRNAME, ApplicationHost
from ..bootstrap.storage_lock import acquire_storage
from ..operations.backup import create, write_record
from ..operations.inventory import OWNER_SUFFIX, Installation, checked_database, reserve_resources, trusted_path
from ..config.settings import (
    DefaultsConfig, LLMDriver, ModelConfig, ProviderConfig, PurposeConfig,
    PurposePriority, RouterConfig, _raw_to_config,
)
from .profile import Profile, ProfileError

ARTIFACTS = "dotclaw-background"


def _router(profile: Profile) -> RouterConfig:
    """用户选择的模型只保存在加密配置内，不向进程环境导出密钥。"""
    settings = profile.settings
    provider = ProviderConfig(
        driver=LLMDriver.OPENAI_CHAT_COMPLETIONS,
        base_url=settings.endpoint,
        api_key=profile.secret or "local",
    )
    chat = PurposeConfig(priority=[PurposePriority(model="desktop-chat")])
    router = RouterConfig(
        defaults=DefaultsConfig(parameters={"max_tokens": 4096}, fallback_enabled=False),
        providers={"desktop": provider},
        models={"desktop-chat": ModelConfig(
            provider="desktop", model_id=settings.model, tokenizer_encoding="cl100k_base",
            capabilities=["chat", "function_calling"],
        )},
        # 历史索引按路由读取可用模型；空列表明确表示未开通向量检索。
        purposes={"chat": chat, "context_compaction": chat, "embedding": PurposeConfig()},
    )
    if settings.vision:
        router.models["desktop-chat"].capabilities.append("vision")
    if settings.transcription:
        router.models["desktop-transcription"] = ModelConfig(
            provider="desktop", model_id=settings.transcription, capabilities=["transcription"],
        )
        router.purposes["transcription"] = PurposeConfig(priority=[PurposePriority(model="desktop-transcription")])
    if settings.embedding:
        router.models["desktop-embedding"] = ModelConfig(
            provider="desktop", model_id=settings.embedding, capabilities=["embedding"],
        )
        router.purposes["embedding"] = PurposeConfig(priority=[PurposePriority(model="desktop-embedding")])
    return router


def _snapshot(root: Path, workspace: Path) -> Path:
    """只在独占业务库时复制，最后写入完整标志，避免恢复半份快照。"""
    backup = root / "backups" / datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    # 归属标记和宿主锁记录的是现场路径，不能在快照内形成另一份有效占用。
    ignore = shutil.ignore_patterns("*.host.lock", "*" + OWNER_SUFFIX)
    shutil.copytree(root / "data", backup / "data", ignore=ignore)
    for name in (".dotclaw", "skills"):
        if (root / name).exists():
            shutil.copytree(root / name, backup / name, ignore=ignore)
    # 用户选择的文件夹可能含有其他资料，只备份本应用管理的产物子目录。
    artifacts = workspace / ARTIFACTS
    if artifacts.is_symlink() or artifacts.is_junction():
        raise ProfileError("后台产物目录不能指向其他位置。")
    if artifacts.is_dir():
        shutil.copytree(artifacts, backup / ARTIFACTS, symlinks=True, ignore=ignore)
    for name in ("version", "profile.bin", "workspace.txt"):
        if (root / name).is_file():
            shutil.copy2(root / name, backup / name)
    (backup / "complete").touch()
    return backup


def record_index_route(host: ApplicationHost) -> None:
    """仅在本机宿主已就绪、仍持锁且配置落盘后，绑定非秘密的索引别名与维度。"""
    install = Installation.from_config(host.config, host.project_root, binding="desktop")
    routes = host.llm_proxy.models_for_purpose("embedding")
    write_record(install.state / "desktop-index.json", {
        "binding": install.credentials_boundary(), "key": routes[0] if routes else "",
        "dimensions": install.embedding_dimensions if routes else 0,
    })


def prepare_update(host: ApplicationHost) -> None:
    """业务宿主有序关闭后重新取锁。失败时父进程必须中止更新。"""
    root = host.project_root
    database = checked_database(root / host.config.personal_tasks.database_path)
    with acquire_storage(database) as owner, ExitStack() as held:
        # 已验签更新的停写窗口。独立生成不含凭据的业务备份，下一次启动仍需重新核对源数据。
        backup_root = trusted_path(root / "operations-backups")
        reserve_resources(database, {"desktop-updates": backup_root, "desktop-private": trusted_path(root / "backups")},
                          release=held)
        backup_root.mkdir(mode=0o700, exist_ok=True)
        install = Installation.from_config(host.config, root, binding="desktop")
        create(install, backup_root / uuid4().hex, owner)
        backup = _snapshot(root, Path(host.config.tools.policy.workspace_root))
        (root / "pending-update").write_text(backup.name, encoding="ascii")


def _prepare(root: Path, resources: Path, workspace: Path, version: str, database: Path) -> None:
    """在宿主独占且尚未迁移数据库时备份，保留用户已有的角色卡。"""
    artifacts = workspace / ARTIFACTS
    if artifacts.is_symlink() or artifacts.is_junction():
        raise ProfileError("后台产物目录不能指向其他位置。")
    if not (root / "workspace.txt").exists() and artifacts.exists() and workspace != root / "workspace":
        raise ProfileError("所选目录已有 dotclaw-background 文件夹，请选择专用空目录。")
    data = root / "data"
    stamp = root / "version"
    recorded = stamp.read_text(encoding="utf-8") if stamp.exists() else None
    pending = root / "pending-update"
    prepared = False
    if pending.exists():
        prepared = (root / "backups" / pending.read_text(encoding="ascii") / "complete").is_file()
        # 安装失败并重新运行旧版时也要消耗标志，避免下次升级复用过期快照。
        pending.unlink()
    if not prepared and recorded != version and any(p for p in data.iterdir() if not p.name.endswith(".host.lock")):
        with ExitStack() as held:
            reserve_resources(database, {"desktop-private": trusted_path(root / "backups")}, release=held)
            _snapshot(root, workspace)
    workspace.mkdir(parents=True, exist_ok=True)
    (root / "skills").mkdir(exist_ok=True)
    cards = root / AGENT_CONFIG_DIRNAME
    cards.mkdir(parents=True, exist_ok=True)
    for card in (resources / "agents").glob("*.yaml"):
        if not (cards / card.name).exists():
            shutil.copyfile(card, cards / card.name)


async def start_local(profile: Profile, root: Path, resources: Path, version: str) -> ApplicationHost:
    """只有内置服务能读取本地业务数据，外部连接不会进入此入口。"""
    settings = profile.settings
    workspace = Path(settings.workspace) if settings.workspace else root / "workspace"
    if not workspace.is_absolute():
        raise ProfileError("请选择完整的工作目录路径。")
    workspace = workspace.resolve()
    if (root.is_relative_to(workspace) or resources.is_relative_to(workspace)
            or workspace.is_relative_to(resources)
            or (workspace.is_relative_to(root) and workspace != root / "workspace")):
        raise ProfileError("工作目录不能包含应用程序、密钥或业务数据。")
    binding = root / "workspace.txt"
    if binding.exists() and Path(binding.read_text(encoding="utf-8")) != workspace:
        raise ProfileError("本机工作区已绑定原工作目录，请使用原目录。")
    raw = yaml.safe_load((resources / "config.example.yaml").read_text(encoding="utf-8"))
    raw.pop("llm")
    raw["tools"]["policy"]["workspace_root"] = str(workspace)
    raw["background"] = {"workspace_root": str(workspace / ARTIFACTS)}
    raw["session"]["directory"] = str(root / "data" / "sessions")
    raw["personal_tasks"]["native_notifications_enabled"] = settings.notifications
    host = ApplicationHost(
        _raw_to_config(raw), root, router_config=_router(profile), desktop_activation=True,
    )
    async with AsyncExitStack() as cleanup:
        cleanup.push_async_callback(host.shutdown)
        database = checked_database(root / host.config.personal_tasks.database_path)
        await host.initialize(prepare_storage=lambda: _prepare(root, resources, workspace, version, database))
        binding.write_text(str(workspace), encoding="utf-8")
        (root / "version").write_text(version, encoding="utf-8")
        cleanup.pop_all()
    return host
