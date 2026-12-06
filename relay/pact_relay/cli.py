"""pact-relay 命令行。

服务端：serve、admin issue-token、admin trust-set、export（直接读数据库，需要在中继所在机器上运行）。
客户端：register、sign session、send、listen、decide、trust（需要 --relay 和令牌）。

令牌优先从环境变量 PACT_RELAY_TOKEN 读取，也可以用 --token；不要把令牌写进仓库或脚本。

退出码：0 成功；1 消息被拒收；2 参数、文件或连接错误。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

from . import client
from .client import ClientError
from .core import RelayCore
from .export import export_session
from .server import RelayServer
from .store import Store, utc_now
from .trust import LEVELS
from .webhook import Notifier

DEFAULT_URL = "ws://127.0.0.1:8765"
DEFAULT_DATA_DIR = "pact-relay-data"
CLASSES = ["handshake", "fact", "judgment", "decision"]


def _read_json(path: str) -> Any:
    try:
        text = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
        return json.loads(text)
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"无法读取 {path}：{exc}") from exc


def _token(args: argparse.Namespace) -> str:
    token = args.token or os.environ.get("PACT_RELAY_TOKEN", "")
    if not token:
        raise SystemExit("缺少令牌：用 --token 或环境变量 PACT_RELAY_TOKEN 提供")
    return token


def _print_verdict(verdict: dict[str, Any]) -> int:
    message_id = verdict.get("message_id")
    msg_type = verdict.get("type")
    if verdict["accepted"]:
        print(f"通过 {message_id} {msg_type}，有效自主度 {verdict['effective']}")
        for warning in verdict.get("warnings", []):
            print(f"  警告 {message_id}：{warning}")
        return 0
    print(f"拒收 {message_id} {msg_type}：" + "；".join(verdict["reasons"]))
    return 1


# ----------------------------------------------------------------------
# 服务端命令
# ----------------------------------------------------------------------
def _open_store(data_dir: str) -> Store:
    return Store(Path(data_dir) / "relay.sqlite3")


def cmd_serve(args: argparse.Namespace) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    store = _open_store(args.data_dir)
    core = RelayCore(store)
    notifier = Notifier(args.webhook, args.feishu_webhook, args.feishu_secret)
    server = RelayServer(core, notifier, ttl_interval=args.ttl_interval)

    async def run() -> None:
        port = await server.start(args.host, args.port)
        print(f"中继已启动 ws://{args.host}:{port}，数据目录 {Path(args.data_dir).resolve()}", file=sys.stderr, flush=True)
        try:
            await asyncio.Event().wait()
        finally:
            await server.close()

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    finally:
        store.close()
    return 0


def cmd_issue_token(args: argparse.Namespace) -> int:
    store = _open_store(args.data_dir)
    try:
        token = store.issue_token(args.principal, args.agent, args.label, utc_now())
    finally:
        store.close()
    identity = f"{args.agent or '（纯主人令牌）'} / {args.principal}"
    print(f"已签发令牌（{identity}），只显示这一次，请妥善保存：", file=sys.stderr)
    print(token)
    return 0


def cmd_trust_set(args: argparse.Namespace) -> int:
    store = _open_store(args.data_dir)
    try:
        record = store.get_trust(args.principal, args.peer, args.cls) or {
            "principal": args.principal,
            "peer": args.peer,
            "class": args.cls,
            "level": "L1",
            "streak": 0,
            "sent": 0,
            "edited": 0,
            "revoked": 0,
        }
        record["level"] = args.level
        store.put_trust(record)
    finally:
        store.close()
    print(f"已设置 {args.principal} -> {args.peer}（{args.cls}）为 {args.level}")
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    store = _open_store(args.data_dir)
    try:
        result = export_session(store, args.session_id, Path(args.dir))
    except KeyError as exc:
        raise SystemExit(str(exc)) from exc
    finally:
        store.close()
    print(f"已导出会话 {result['session']}：{result['messages']} 条消息 -> {result['dest']}")
    return 0


# ----------------------------------------------------------------------
# 客户端命令
# ----------------------------------------------------------------------
def _run(coro: Any) -> Any:
    try:
        return asyncio.run(coro)
    except (ClientError, OSError) as exc:
        raise SystemExit(str(exc)) from exc


def cmd_register(args: argparse.Namespace) -> int:
    obj = _read_json(args.file)
    result = _run(client.register(args.relay, _token(args), args.kind, obj))
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_sign(args: argparse.Namespace) -> int:
    result = _run(client.sign_session(args.relay, _token(args), args.session_id))
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_send(args: argparse.Namespace) -> int:
    message = _read_json(args.file)
    verdict = _run(client.send_message(args.relay, _token(args), message))
    return _print_verdict(verdict)


def cmd_listen(args: argparse.Namespace) -> int:
    def emit(frame: dict[str, Any]) -> None:
        print(json.dumps(frame, ensure_ascii=False), flush=True)

    try:
        _run(client.listen(args.relay, _token(args), emit))
    except KeyboardInterrupt:
        pass
    return 0


def cmd_decide(args: argparse.Namespace) -> int:
    verdict = _run(client.decide(args.relay, _token(args), args.message_id, args.option, args.text))
    return _print_verdict(verdict)


def cmd_trust(args: argparse.Namespace) -> int:
    records = _run(client.trust_records(args.relay, _token(args)))
    if not records:
        print("没有信任记录（未设置的组合按 L1 计算）")
        return 0
    for record in records:
        line = (
            f"{record['principal']} -> {record['peer']} [{record['class']}] 等级 {record['level']}"
            f"，连续 {record['streak']}，发出 {record['sent']}，修改 {record['edited']}，撤回 {record['revoked']}"
        )
        print(line)
        if record.get("suggestion"):
            print(f"  建议：{record['suggestion']}")
    return 0


# ----------------------------------------------------------------------
# 参数解析
# ----------------------------------------------------------------------
def _add_client_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--relay", default=os.environ.get("PACT_RELAY_URL", DEFAULT_URL), help="中继地址，默认 %(default)s")
    parser.add_argument("--token", help="令牌（默认读取环境变量 PACT_RELAY_TOKEN）")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pact-relay", description="Pact 中继服务与客户端。")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="启动中继")
    serve.add_argument("--host", default="127.0.0.1", help="监听地址，内网部署填内网网卡地址")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--data-dir", default=DEFAULT_DATA_DIR, help="数据目录（存放 relay.sqlite3）")
    serve.add_argument("--webhook", action="append", default=[], metavar="URL", help="通用 JSON POST 通知地址，可多次指定")
    serve.add_argument("--feishu-webhook", action="append", default=[], metavar="URL", help="飞书自定义机器人地址，可多次指定")
    serve.add_argument(
        "--feishu-secret",
        default=os.environ.get("PACT_FEISHU_SECRET"),
        help="飞书机器人启用签名校验时的密钥，默认读取环境变量 PACT_FEISHU_SECRET",
    )
    serve.add_argument("--ttl-interval", type=float, default=5.0, help="TTL 检查间隔（秒）")
    serve.set_defaults(func=cmd_serve)

    admin = sub.add_parser("admin", help="本机管理命令（直接读写数据库）")
    admin_sub = admin.add_subparsers(dest="admin_command", required=True)
    issue = admin_sub.add_parser("issue-token", help="给 Agent 和主人签发令牌")
    issue.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
    issue.add_argument("--agent", help="Agent ID，如 bot:alice-backend；不填则为纯主人令牌")
    issue.add_argument("--principal", required=True, help="主人 ID，如 feishu:ou_alice")
    issue.add_argument("--label", help="备注")
    issue.set_defaults(func=cmd_issue_token)
    trust_set = admin_sub.add_parser("trust-set", help="主人确认后设置信任等级（中继不自动升级）")
    trust_set.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
    trust_set.add_argument("--principal", required=True)
    trust_set.add_argument("--peer", required=True, help="对端主人 ID")
    trust_set.add_argument("--class", dest="cls", choices=CLASSES, required=True)
    trust_set.add_argument("--level", choices=LEVELS, required=True)
    trust_set.set_defaults(func=cmd_trust_set)

    export = sub.add_parser("export", help="把会话导出为 SPEC 10.2 节的目录结构")
    export.add_argument("session_id")
    export.add_argument("dir")
    export.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
    export.set_defaults(func=cmd_export)

    register = sub.add_parser("register", help="登记名片、授权书或会话")
    register.add_argument("kind", choices=["card", "mandate", "session"])
    register.add_argument("file", help="JSON 文件，- 表示标准输入")
    _add_client_args(register)
    register.set_defaults(func=cmd_register)

    sign = sub.add_parser("sign", help="主人签署会话")
    sign.add_argument("kind", choices=["session"])
    sign.add_argument("session_id")
    _add_client_args(sign)
    sign.set_defaults(func=cmd_sign)

    send = sub.add_parser("send", help="发送一条消息，打印通过或拒收原因")
    send.add_argument("file", help="消息 JSON 文件，- 表示标准输入")
    _add_client_args(send)
    send.set_defaults(func=cmd_send)

    listen = sub.add_parser("listen", help="保持连接，把收到的消息逐行以 JSON 输出到标准输出")
    _add_client_args(listen)
    listen.set_defaults(func=cmd_listen)

    decide = sub.add_parser("decide", help="主人对一条升级做裁决")
    decide.add_argument("message_id", help="escalate 消息的 ID")
    decide.add_argument("--option", type=int, required=True, help="选项编号，从 1 开始")
    decide.add_argument("--text", help="裁决说明，默认使用选项的文字")
    _add_client_args(decide)
    decide.set_defaults(func=cmd_decide)

    trust = sub.add_parser("trust", help="查看自己主人的信任记录和升级建议")
    _add_client_args(trust)
    trust.set_defaults(func=cmd_trust)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
