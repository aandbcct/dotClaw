"""离线读取旧配置与旧宿主注册快照，只在新目录生成迁移副本。"""

from __future__ import annotations

import argparse
from pathlib import Path

import yaml

from .settings import _parse_rbac


def migrate(source: Path, inventory: Path, output: Path) -> None:
    """保留全局配置和各身份原有资源规则，按旧筛选逻辑展开空名单。"""
    config = yaml.safe_load((source / "config.yaml").read_text(encoding="utf-8"))
    if "rbac" in config:
        raise ValueError("源配置已有 RBAC，禁止混合迁移")
    enabled = {line.strip() for line in inventory.read_text(encoding="utf-8-sig").splitlines() if line.strip()}
    enabled.discard("delegate")
    cards = {}
    bindings, roles = {}, {}
    for path in sorted((source / ".dotclaw/agentConfig").glob("*.yaml")):
        card = yaml.safe_load(path.read_text(encoding="utf-8"))
        agent_id = card["agent_id"]
        if agent_id in bindings or "default_tools" in card:
            raise ValueError(f"重复身份或角色卡已迁移: {agent_id}")
        old = card.pop("allowed_tools", [])
        if not isinstance(old, list) or not all(isinstance(name, str) for name in old):
            raise ValueError(f"旧工具名单格式错误: {agent_id}")
        if agent_id == "background-default" and not old:
            raise ValueError("旧后台卡不允许空工具名单，不能按普通身份展开")
        available = enabled.copy()
        if agent_id != "background-default":
            available.discard("builtin.background.save_artifact")
        elif "delegate" in old:
            available.add("delegate")
        selected = (available.intersection(old) if old else
                    {name for name in available if not name.startswith("builtin.assistant.")})
        retained = sorted(selected)
        print(f"{agent_id} 保留 {retained}，未激活 {sorted(set(old) - selected)}")
        card["default_tools"] = retained
        bindings[agent_id] = agent_id
        rules = card.pop("policy_rules", None)
        roles[agent_id] = {"tools": retained, "rules": {} if rules is None else rules}
        cards[path.name] = card
    if "personal-assistant" not in bindings:
        raise ValueError("缺少旧 personal-assistant 角色卡")
    if "background-default" not in bindings:
        # 旧宿主在没有后台角色卡时使用固定的内置名单。
        bindings["background-default"] = "background-default"
        roles["background-default"] = {
            "tools": sorted(enabled.intersection({
                "builtin.files.read_text", "builtin.files.write_text", "builtin.files.list_directory",
                "builtin.web.search", "builtin.background.save_artifact",
            }) | {"delegate"}),
            "rules": {},
        }
    config["rbac"] = {"bindings": bindings, "roles": roles}
    _parse_rbac(config["rbac"])
    output.mkdir()
    directory = output / ".dotclaw/agentConfig"
    directory.mkdir(parents=True)
    for name, card in cards.items():
        (directory / name).write_text(yaml.safe_dump(card, allow_unicode=True, sort_keys=False), encoding="utf-8")
    (output / "config.yaml").write_text(yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="旧配置根目录")
    parser.add_argument("inventory", type=Path, help="旧宿主启用的注册工具名，每行一项")
    parser.add_argument("output", type=Path, help="全新输出目录，不覆盖旧配置")
    args = parser.parse_args()
    migrate(args.source, args.inventory, args.output)
