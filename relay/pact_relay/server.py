"""WebSocket 网络层。

每个 Agent 或主人用令牌主动连入。服务端只做三件事：认证（Authorization: Bearer），
把请求交给 RelayCore，把 RelayCore 产生的投递推给在线连接。离线的投递留在数据库里，
连上时按序补发，对方用 ack 确认后才算送达。
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from typing import Any

from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from .core import Identity, RelayCore, RelayError
from .webhook import Notifier

log = logging.getLogger("pact_relay.server")

UNAUTHORIZED_CODE = 4401


def bearer_token(header: str | None) -> str | None:
    if not header or not header.startswith("Bearer "):
        return None
    return header[len("Bearer ") :].strip() or None


def encode_delivery(row: sqlite3.Row) -> str:
    """把 outbox 的一行编码成发给客户端的 deliver 帧。"""
    payload: dict[str, Any] = json.loads(row["payload"])
    frame = {"op": "deliver", "seq": row["seq"], "kind": row["kind"], **payload}
    return json.dumps(frame, ensure_ascii=False)


class RelayServer:
    def __init__(self, core: RelayCore, notifier: Notifier | None = None, ttl_interval: float = 5.0) -> None:
        self.core = core
        self.notifier = notifier or Notifier()
        self.ttl_interval = ttl_interval
        self._connections: dict[str, set[ServerConnection]] = {}
        self._server: Server | None = None
        self._ttl_task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    async def start(self, host: str = "127.0.0.1", port: int = 8765) -> int:
        """开始监听，返回实际端口（port=0 时由系统分配）。"""
        self._server = await serve(self.handle, host, port)
        self._ttl_task = asyncio.create_task(self._ttl_loop())
        return int(self._server.sockets[0].getsockname()[1])

    async def close(self) -> None:
        if self._ttl_task is not None:
            self._ttl_task.cancel()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        await self.notifier.drain()

    async def serve_forever(self, host: str, port: int) -> None:
        await self.start(host, port)
        assert self._server is not None
        await self._server.serve_forever()

    # ------------------------------------------------------------------
    # 连接处理
    # ------------------------------------------------------------------
    async def handle(self, conn: ServerConnection) -> None:
        identity = self.core.authenticate(bearer_token(conn.request.headers.get("Authorization")))
        if identity is None:
            await conn.close(code=UNAUTHORIZED_CODE, reason="令牌无效")
            return
        key = identity.key
        # 注册连接与取快照之间没有 await，保证离线队列不重复也不遗漏
        backlog = self.core.pending_for(key)
        self._connections.setdefault(key, set()).add(conn)
        try:
            for row in backlog:
                await conn.send(encode_delivery(row))
            async for raw in conn:
                reply = await self._dispatch(identity, raw)
                await self._flush()
                await conn.send(json.dumps(reply, ensure_ascii=False))
        except ConnectionClosed:
            pass
        finally:
            peers = self._connections.get(key)
            if peers is not None:
                peers.discard(conn)
                if not peers:
                    del self._connections[key]

    async def _dispatch(self, identity: Identity, raw: Any) -> dict[str, Any]:
        req = None
        try:
            frame = json.loads(raw)
            if not isinstance(frame, dict):
                raise RelayError("请求必须是 JSON 对象")
            req = frame.get("req")
            op = frame.get("op")
            if op == "register":
                result = self._register(identity, frame["kind"], frame["object"])
            elif op == "sign":
                result = self.core.sign_session(identity, frame["session"])
            elif op == "send":
                result = {"verdict": self.core.send(identity, frame["message"])}
            elif op == "ack":
                result = {"acked": self.core.ack(identity, int(frame["seq"]))}
            elif op == "get":
                result = {"message": self.core.get_message(identity, frame["message_id"])}
            elif op == "trust":
                result = {"records": self.core.trust_view(identity)}
            elif op == "ping":
                result = {}
            elif op == "whoami":
                result = {"identity": {"principal": identity.principal, "agent": identity.agent, "key": identity.key}}
            else:
                raise RelayError(f"未知操作：{op}")
            return {"op": "result", "req": req, "ok": True, **result}
        except RelayError as exc:
            return {"op": "result", "req": req, "ok": False, "error": str(exc)}
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            return {"op": "result", "req": req, "ok": False, "error": f"请求格式错误：{exc}"}
        except Exception as exc:  # noqa: BLE001 — 任何未预料的错误都回给客户端，不能断开其他连接
            log.exception("处理请求失败")
            return {"op": "result", "req": req, "ok": False, "error": f"服务端错误：{exc}"}

    def _register(self, identity: Identity, kind: str, obj: dict[str, Any]) -> dict[str, Any]:
        if kind == "card":
            return self.core.register_card(identity, obj)
        if kind == "mandate":
            return self.core.register_mandate(identity, obj)
        if kind == "session":
            return self.core.register_session(identity, obj)
        raise RelayError(f"未知的登记类型：{kind}")

    # ------------------------------------------------------------------
    # 推送与定时任务
    # ------------------------------------------------------------------
    async def _flush(self) -> None:
        pushes, notifications = self.core.drain()
        for key, row in pushes:
            frame = encode_delivery(row)
            for conn in list(self._connections.get(key, ())):
                try:
                    await conn.send(frame)
                except ConnectionClosed:
                    pass
        for event in notifications:
            self.notifier.schedule(event)

    async def _ttl_loop(self) -> None:
        while True:
            await asyncio.sleep(self.ttl_interval)
            try:
                self.core.tick()
                await self._flush()
            except Exception:  # noqa: BLE001 — 单次 TTL 检查失败不能让循环退出
                log.exception("TTL 检查失败")
