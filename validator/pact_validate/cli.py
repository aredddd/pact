"""pact-validate 命令行入口。

用法：
    pact-validate --session <session.json> --mandate <file>... --messages <messages.json> [--trust <trust.json>]

退出码：0 全部通过；1 有消息被拒收；2 输入文件无法读取或格式错误。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import jsonschema

from .checker import Checker, load_schemas, load_trust

DEFAULT_SCHEMA_DIR = Path(__file__).resolve().parents[2] / "schemas"


def _read_json(path: str) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"无法读取 {path}: {exc}") from exc


def _validate_document(name: str, data: Any, schema: dict[str, Any]) -> None:
    """对会话和授权书做 schema 校验，失败则退出 2。"""
    errors = sorted(jsonschema.Draft202012Validator(schema).iter_errors(data), key=lambda e: list(e.path))
    if errors:
        first = errors[0]
        location = "/".join(str(p) for p in first.path) or "根对象"
        raise SystemExit(f"{name} 格式不合规：{location}: {first.message}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pact-validate",
        description="按 SPEC.md 第 12 节检查 Pact 消息是否合规，逐条输出通过或拒收原因。",
    )
    parser.add_argument("--session", required=True, help="会话定义文件（session.json）")
    parser.add_argument("--mandate", required=True, nargs="+", help="参与者的授权书文件，可多个")
    parser.add_argument("--messages", required=True, help="消息数组文件（messages.json）")
    parser.add_argument("--trust", help="信任记录文件；不提供时不检查信任层（会打印提示）")
    parser.add_argument(
        "--schemas",
        default=str(DEFAULT_SCHEMA_DIR),
        help=f"schema 目录，默认 {DEFAULT_SCHEMA_DIR}",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    schemas = load_schemas(Path(args.schemas))

    session = _read_json(args.session)
    _validate_document("会话", session, schemas["session"])

    mandates: dict[str, dict[str, Any]] = {}
    for path in args.mandate:
        data = _read_json(path)
        _validate_document(f"授权书 {path}", data, schemas["mandate"])
        if data["id"] in mandates:
            raise SystemExit(f"授权书 id 重复：{data['id']}")
        mandates[data["id"]] = data

    messages = _read_json(args.messages)
    if not isinstance(messages, list):
        raise SystemExit("消息文件必须是 JSON 数组")

    trust = None
    if args.trust:
        try:
            trust = load_trust(_read_json(args.trust))
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc

    checker = Checker(session, mandates, messages, trust)
    verdicts = checker.run(jsonschema.Draft202012Validator(schemas["message"]))

    print(f"会话 {session['id']}（状态 {session['state']}）：共 {len(verdicts)} 条消息")
    if trust is None:
        print("提示：未提供 --trust，信任层未检查。")
    rejected = 0
    for v in verdicts:
        if v.accepted:
            level = f"，有效自主度 {v.effective}" if v.effective else ""
            print(f"通过 {v.message_id} {v.msg_type}{level}")
        else:
            rejected += 1
            print(f"拒收 {v.message_id} {v.msg_type}：" + "；".join(v.reasons))
        for warning in v.warnings:
            print(f"  警告 {v.message_id}：{warning}")
    print(f"结果：通过 {len(verdicts) - rejected} 条，拒收 {rejected} 条")
    return 1 if rejected else 0


if __name__ == "__main__":
    sys.exit(main())
