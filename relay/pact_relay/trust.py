"""信任记录的计数与升降级建议（SPEC 第 8 节）。

中继只做两件事：记录计数，并在满足条件时给出升级建议。自动升级不做；
升级必须由主人通过 admin trust-set 确认后才生效。
"""

from __future__ import annotations

from typing import Any

LEVELS = ["L1", "L2", "L3"]
DEFAULT_LEVEL = "L1"
PROMOTE_AFTER = 20          # SPEC 第 8 节默认值：连续 20 次原样放行
MAX_EDIT_RATE = 0.05        # 修改率上限 5%


def new_record(principal: str, peer: str, msg_class: str) -> dict[str, Any]:
    return {
        "principal": principal,
        "peer": peer,
        "class": msg_class,
        "level": DEFAULT_LEVEL,
        "streak": 0,
        "sent": 0,
        "edited": 0,
        "revoked": 0,
    }


def record_sent(record: dict[str, Any]) -> dict[str, Any]:
    """一条消息被原样放行：计数加一，连续次数加一。"""
    record["sent"] += 1
    record["streak"] += 1
    return record


def record_correction(record: dict[str, Any], kind: str) -> dict[str, Any]:
    """撤回（kind=revoked）或发出后被纠正（kind=edited）：立即降一级，连续次数清零。"""
    if kind not in {"revoked", "edited"}:
        raise ValueError(f"未知的修正类型：{kind}")
    record[kind] += 1
    record["streak"] = 0
    index = LEVELS.index(record["level"])
    record["level"] = LEVELS[max(index - 1, 0)]
    return record


def suggestion(record: dict[str, Any]) -> str | None:
    """满足条件时给出升级建议文字；不改变记录本身。"""
    index = LEVELS.index(record["level"])
    if index >= len(LEVELS) - 1:
        return None
    if record["streak"] < PROMOTE_AFTER:
        return None
    sent = record["sent"]
    if sent and record["edited"] / sent > MAX_EDIT_RATE:
        return None
    target = LEVELS[index + 1]
    return f"连续 {record['streak']} 次原样放行，建议由 {record['level']} 升到 {target}，需主人确认"
