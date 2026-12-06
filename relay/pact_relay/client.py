"""客户端连接：WebSocket 封装、请求应答匹配、断线重连的监听循环。

命令行和测试都通过这里和中继通信。投递是至少一次：消息在打印或交给回调之后才 ack，
因此进程在 ack 之前退出时，下次连上会再收到同一条（按 seq 可去重）。
"""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

UNAUTHORIZED_CODE = 4401
PRINCIPAL_PREFIX = "principal:"


class ClientError(Exception):
    """请求失败或连接异常。"""


class AuthError(ClientError):
    """令牌无效，重连没有意义。"""


class RelayConnection:
    """一条到中继的连接。进入上下文时会先 ping 一次，令牌无效会直接抛 AuthError。"""

    def __init__(self, url: str, token: str, timeout: float = 30.0) -> None:
        self.url = url
        self.token = token
        self.timeout = timeout
        self.inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._ws: ClientConnection | None = None
        self._reader: asyncio.Task[None] | None = None
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._closed = False

    async def __aenter__(self) -> RelayConnection:
        try:
            self._ws = await connect(self.url, additional_headers={"Authorization": f"Bearer {self.token}"})
        except OSError as exc:
            raise ClientError(f"无法连接中继 {self.url}：{exc}") from exc
        self._reader = asyncio.create_task(self._read())
        try:
            await self.request("ping")
        except ClientError:
            await self.close()
            raise
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    async def close(self) -> None:
        if self._ws is not None:
            await self._ws.close()
        if self._reader is not None:
            self._reader.cancel()
            try:
                await self._reader
            except (asyncio.CancelledError, ConnectionClosed):
                pass

    async def _read(self) -> None:
        assert self._ws is not None
        code = None
        try:
            async for raw in self._ws:
                frame = json.loads(raw)
                if frame.get("op") == "result":
                    future = self._pending.pop(frame.get("req"), None)
                    if future is not None and not future.done():
                        future.set_result(frame)
                    continue
                await self.inbox.put(frame)
        except ConnectionClosed:
            pass
        finally:
            code = self._ws.close_code
            self._closed = True
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(_lost(code))
            self._pending.clear()
            await self.inbox.put({"op": "closed", "code": code})

    async def request(self, op: str, **fields: Any) -> dict[str, Any]:
        if self._closed or self._ws is None:
            raise _lost(self._ws.close_code if self._ws else None)
        req = uuid.uuid4().hex
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[req] = future
        try:
            await self._ws.send(json.dumps({"op": op, "req": req, **fields}, ensure_ascii=False))
        except ConnectionClosed as exc:
            self._pending.pop(req, None)
            raise _lost(exc.rcvd.code if exc.rcvd else None) from exc
        frame = await asyncio.wait_for(future, self.timeout)
        if not frame.get("ok"):
            raise ClientError(frame.get("error", "未知错误"))
        return frame

    async def ack(self, seq: int) -> None:
        await self.request("ack", seq=seq)


def _lost(code: int | None) -> ClientError:
    if code == UNAUTHORIZED_CODE:
        return AuthError("令牌无效或已被撤销")
    return ClientError(f"连接已断开（关闭码 {code}）")


# ----------------------------------------------------------------------
# 面向命令的操作
# ----------------------------------------------------------------------
async def _with_connection(url: str, token: str, action: Callable[[RelayConnection], Any]) -> Any:
    async with RelayConnection(url, token) as conn:
        return await action(conn)


async def send_message(url: str, token: str, message: dict[str, Any]) -> dict[str, Any]:
    async def action(conn: RelayConnection) -> dict[str, Any]:
        return (await conn.request("send", message=message))["verdict"]

    return await _with_connection(url, token, action)


async def register(url: str, token: str, kind: str, obj: dict[str, Any]) -> dict[str, Any]:
    async def action(conn: RelayConnection) -> dict[str, Any]:
        frame = await conn.request("register", kind=kind, object=obj)
        return {key: value for key, value in frame.items() if key not in {"op", "req", "ok"}}

    return await _with_connection(url, token, action)


async def sign_session(url: str, token: str, session_id: str) -> dict[str, Any]:
    async def action(conn: RelayConnection) -> dict[str, Any]:
        frame = await conn.request("sign", session=session_id)
        return {key: value for key, value in frame.items() if key not in {"op", "req", "ok"}}

    return await _with_connection(url, token, action)


async def trust_records(url: str, token: str) -> list[dict[str, Any]]:
    async def action(conn: RelayConnection) -> list[dict[str, Any]]:
        return (await conn.request("trust"))["records"]

    return await _with_connection(url, token, action)


async def whoami(url: str, token: str) -> dict[str, Any]:
    async def action(conn: RelayConnection) -> dict[str, Any]:
        return (await conn.request("whoami"))["identity"]

    return await _with_connection(url, token, action)


def build_decide(
    escalation: dict[str, Any], principal: str, option_index: int, text: str | None = None, now: datetime | None = None
) -> dict[str, Any]:
    """根据升级消息构造主人的 decide 消息。option_index 从 1 开始。"""
    if escalation.get("type") != "escalate":
        raise ClientError("只能对 escalate 消息做裁决")
    options = escalation.get("options", [])
    if not 1 <= option_index <= len(options):
        raise ClientError(f"选项编号必须在 1 到 {len(options)} 之间")
    principal_key = PRINCIPAL_PREFIX + principal
    if principal_key not in escalation["to"]:
        raise ClientError("该主人不是这条升级的收件人")
    agents = {t for t in escalation["to"] if not t.startswith(PRINCIPAL_PREFIX)}
    agents.add(escalation["from"])
    moment = (now or datetime.now(timezone.utc)).replace(microsecond=0)
    label = options[option_index - 1]["label"]
    return {
        "pact": "0",
        "id": uuid.uuid4().hex,
        "session": escalation["session"],
        "from": principal_key,
        "to": sorted(agents),
        "on_behalf_of": principal,
        "type": "decide",
        "class": "decision",
        "ref": escalation["ref"],
        "text": text or label,
        "in_reply_to": escalation["id"],
        "autonomy": "L0",
        "transport": "session",
        "created_at": moment.isoformat(),
    }


async def decide(url: str, token: str, message_id: str, option_index: int, text: str | None = None) -> dict[str, Any]:
    async def action(conn: RelayConnection) -> dict[str, Any]:
        identity = (await conn.request("whoami"))["identity"]
        if identity["agent"] is not None:
            raise ClientError("decide 只能用主人令牌发出（issue-token 时不带 --agent）")
        frame = await conn.request("get", message_id=message_id)
        escalation = frame["message"]
        if escalation is None:
            raise ClientError(f"找不到消息 {message_id}，或你不是它的收件人")
        message = build_decide(escalation, identity["principal"], option_index, text)
        return (await conn.request("send", message=message))["verdict"]

    return await _with_connection(url, token, action)


async def listen(
    url: str,
    token: str,
    emit: Callable[[dict[str, Any]], None],
    *,
    stop: asyncio.Event | None = None,
    max_delay: float = 30.0,
    log: Callable[[str], None] | None = None,
) -> None:
    """保持连接，每收到一条投递就调用 emit，emit 之后 ack。断线指数退避重连；令牌无效时退出。"""
    say = log or (lambda text: print(text, file=sys.stderr, flush=True))
    delay = 1.0
    while stop is None or not stop.is_set():
        try:
            async with RelayConnection(url, token) as conn:
                say(f"已连接 {url}")
                delay = 1.0
                while True:
                    frame = await conn.inbox.get()
                    if frame.get("op") == "closed":
                        raise ClientError(f"连接已断开（关闭码 {frame.get('code')}）")
                    if frame.get("op") != "deliver":
                        continue
                    emit(frame)
                    await conn.ack(frame["seq"])
        except AuthError:
            raise
        except (ClientError, OSError) as exc:
            say(f"连接中断：{exc}；{delay:.0f} 秒后重连")
        if stop is not None and stop.is_set():
            return
        await asyncio.sleep(delay)
        delay = min(delay * 2, max_delay)
