from __future__ import annotations

import json
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from .runtime_paths import resolve_runtime_paths

RULES_PATH = resolve_runtime_paths().production_rules_path

DEFAULT_RULES: list[dict[str, Any]] = [
    {
        "rule_id": "safe-zone-face",
        "category": "安全区",
        "trigger": "出现真人主体",
        "rule": "标题、证据窗和字幕不得遮挡眼睛、嘴部与手势核心区",
        "source": "system",
        "active": True,
    },
    {
        "rule_id": "title-extension",
        "category": "标题",
        "trigger": "口播需要文字强化",
        "rule": "标题必须解释、总结或扩展口播，不得逐字复读字幕",
        "source": "system",
        "active": True,
    },
    {
        "rule_id": "evidence-fit",
        "category": "证据",
        "trigger": "出现数据、产品、案例或公开信息",
        "rule": "证据必须卡住当前语义和节奏，并在发布前确认来源与授权",
        "source": "system",
        "active": True,
    },
    {
        "rule_id": "thirty-second-batch",
        "category": "工程",
        "trigger": "成片超过30秒",
        "rule": "每30秒独立制作和验收，通过后再进入下一批，禁止整条一次性漂移",
        "source": "system",
        "active": True,
    },
    {
        "rule_id": "licensed-assets",
        "category": "素材",
        "trigger": "插入外部画面或声音",
        "rule": "只使用已确认授权的素材；相关不等于适合，仍需人工确认语义和镜头重心",
        "source": "system",
        "active": True,
    },
    {
        "rule_id": "export-color",
        "category": "导出",
        "trigger": "生成最终文件",
        "rule": "检查竖屏、安全边距、H.264/AAC、长静音和导出偏色",
        "source": "system",
        "active": True,
    },
]


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _clean(value: Any, limit: int = 240) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def load_custom_rules(path: Path = RULES_PATH) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    rules = payload.get("rules", []) if isinstance(payload, dict) else []
    return [item for item in rules if isinstance(item, dict)]


def load_production_rules(path: Path = RULES_PATH) -> dict[str, Any]:
    custom = load_custom_rules(path)
    return {
        "version": "1.0",
        "rules": [*DEFAULT_RULES, *custom],
        "default_count": len(DEFAULT_RULES),
        "custom_count": len(custom),
        "message": "每次返修都可以沉淀成下一次自动遵守的规则",
    }


def add_production_rule(
    *, category: str, trigger: str, rule: str, source_job_id: str = "", path: Path = RULES_PATH
) -> dict[str, Any]:
    category = _clean(category, 24)
    trigger = _clean(trigger, 100)
    rule = _clean(rule, 240)
    source_job_id = _clean(source_job_id, 40)
    if not category or not trigger or not rule:
        raise ValueError("规则分类、触发场景和必须遵守的规则都不能为空")
    custom = load_custom_rules(path)
    normalized = rule.replace(" ", "")
    existing = next(
        (
            item
            for item in [*DEFAULT_RULES, *custom]
            if str(item.get("rule", "")).replace(" ", "") == normalized
        ),
        None,
    )
    if existing:
        return existing
    item = {
        "rule_id": f"custom-{uuid.uuid4().hex[:10]}",
        "category": category,
        "trigger": trigger,
        "rule": rule,
        "source": "correction",
        "source_job_id": source_job_id,
        "created_at": now_iso(),
        "active": True,
    }
    custom.append(item)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps({"version": "1.0", "rules": custom}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(path)
    return item
