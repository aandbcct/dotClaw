"""旧版迁移样本先走真实离线备份，避免用空回执跳过准入。"""

from pathlib import Path
from uuid import uuid4

import yaml

from dotclaw.bootstrap.storage_lock import acquire_storage
from dotclaw.operations.backup import create
from dotclaw.operations.inventory import Installation


def prepare_upgrade(database: Path) -> None:
    """样本目录来自各用例的 tmp_path，已有数据只在该临时安装内处理。"""
    root = database.parent / (database.name + ".installation")
    root.mkdir(exist_ok=True)
    config = root / "config.yaml"
    config.write_text(yaml.safe_dump({"personal_tasks": {"database_path": str(database)}}), encoding="utf-8")
    install = Installation.read(config)
    with acquire_storage(database) as owner:
        create(install, root / ("backup-" + uuid4().hex), owner)
