"""把一个会话从中继数据库导出为 SPEC 第 10.2 节的共享 git 目录结构。

yaml 文件写成 JSON 文本：JSON 是 YAML 的子集，解析器都能读，且不需要额外依赖。
log/ 里包含被拒的消息，并在 relay_verdict 字段里标明拒收原因，便于审计。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .store import Store


def _dump(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _safe(text: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in text)


def export_session(store: Store, session_id: str, dest: Path) -> dict[str, Any]:
    session = store.get_session(session_id)
    if session is None:
        raise KeyError(f"会话 {session_id} 不存在")
    dest.mkdir(parents=True, exist_ok=True)
    _dump(dest / "session.yaml", session)

    for name in ("contracts", "evidence"):
        (dest / name).mkdir(exist_ok=True)
        (dest / name / ".gitkeep").touch()

    log_dir = dest / "log"
    log_dir.mkdir(exist_ok=True)
    count = 0
    for row in store.all_message_rows(session_id):
        count += 1
        body = json.loads(row["body"])
        body["relay_verdict"] = {
            "status": row["status"],
            "reasons": json.loads(row["reasons"]),
            "received_at": row["received_at"],
        }
        name = f"{row['seq']:04d}-{_safe(row['from_id'])}-{_safe(str(row['type']))}.yaml"
        _dump(log_dir / name, body)

    _dump(dest / "cleanup.yaml", session.get("cleanup", []))
    return {"session": session_id, "messages": count, "dest": str(dest)}
