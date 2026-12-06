"""通知 webhook：通用 JSON POST，以及飞书自定义机器人的消息格式适配。

飞书格式只使用公开文档中的自定义机器人消息结构：
  {"msg_type": "text", "content": {"text": "..."}}
启用签名校验时，附加 timestamp 和 sign 字段，签名算法为
base64(HMAC-SHA256(key = "{timestamp}\\n{secret}", message = 空))。

通知是尽力而为：发送失败只记日志，不影响消息投递。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import time
import urllib.request
from typing import Any

log = logging.getLogger("pact_relay.webhook")


def feishu_sign(timestamp: int, secret: str) -> str:
    key = f"{timestamp}\n{secret}".encode("utf-8")
    return base64.b64encode(hmac.new(key, b"", digestmod=hashlib.sha256).digest()).decode("ascii")


def feishu_text(event: dict[str, Any]) -> str:
    """把一个事件压成给人看的几行文字。"""
    if event.get("event") == "escalate":
        msg = event["message"]
        lines = [f"【Pact 升级】会话 {msg.get('session')}", f"问题：{msg.get('text', '')}"]
        for index, option in enumerate(msg.get("options", []), start=1):
            mark = "（建议）" if option.get("recommended") else ""
            lines.append(f"选项 {index}：{option.get('label', '')}{mark}")
        if msg.get("deadline"):
            lines.append(f"截止：{msg['deadline']}")
        lines.append(f"消息 ID：{msg.get('id')}")
        return "\n".join(lines)
    if event.get("event") == "ttl_expired":
        pending = event.get("pending_cleanup", [])
        names = "、".join(item["id"] for item in pending) or "无"
        return f"【Pact 超时】会话 {event.get('session')} 已进入 closing，待回滚：{names}"
    return f"【Pact】{event.get('event')}：会话 {event.get('session')}"


def feishu_body(event: dict[str, Any], secret: str | None = None, now: int | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"msg_type": "text", "content": {"text": feishu_text(event)}}
    if secret:
        timestamp = int(now if now is not None else time.time())
        body["timestamp"] = str(timestamp)
        body["sign"] = feishu_sign(timestamp, secret)
    return body


class Notifier:
    """把事件发给配置的 webhook。generic 发完整 JSON，feishu 发飞书文本格式。"""

    def __init__(
        self,
        generic_urls: list[str] | None = None,
        feishu_urls: list[str] | None = None,
        feishu_secret: str | None = None,
        timeout: float = 5.0,
    ) -> None:
        self.generic_urls = list(generic_urls or [])
        self.feishu_urls = list(feishu_urls or [])
        self.feishu_secret = feishu_secret
        self.timeout = timeout
        self._tasks: set[asyncio.Task[Any]] = set()

    @property
    def enabled(self) -> bool:
        return bool(self.generic_urls or self.feishu_urls)

    def schedule(self, event: dict[str, Any]) -> None:
        """在事件循环里后台发送，不阻塞调用方。"""
        if not self.enabled:
            return
        task = asyncio.ensure_future(self.notify(event))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def notify(self, event: dict[str, Any]) -> list[tuple[str, int | str]]:
        results: list[tuple[str, int | str]] = []
        for url in self.generic_urls:
            results.append((url, await asyncio.to_thread(self._post, url, event)))
        for url in self.feishu_urls:
            body = feishu_body(event, self.feishu_secret)
            results.append((url, await asyncio.to_thread(self._post, url, body)))
        return results

    async def drain(self) -> None:
        """等待所有已排队的通知发完（测试和退出时用）。"""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    def _post(self, url: str, body: dict[str, Any]) -> int | str:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.status
        except Exception as exc:  # noqa: BLE001 — 通知失败不能影响消息流转
            log.warning("webhook 发送失败 %s: %s", url, exc)
            return f"error: {exc}"
