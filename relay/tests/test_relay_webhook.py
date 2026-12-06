"""升级通知：通用 JSON webhook 与飞书自定义机器人格式。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import time
from pathlib import Path

from pact_relay import client
from pact_relay.webhook import feishu_body, feishu_sign, feishu_text

from relay_test_support import (
    ALICE_AGENT,
    BOB,
    BOB_AGENT,
    FakeWebhook,
    RelayHarness,
    issue_all,
    now_iso,
    start_qa_session,
)


def _escalate(session_id: str, msg_id: str, *, recommended: bool = True) -> dict:
    options = [{"label": "不算缺陷", "recommended": recommended}, {"label": "算缺陷"}]
    if not recommended:
        options = [{"label": "不算缺陷"}, {"label": "算缺陷"}]
    return {
        "pact": "0",
        "id": msg_id,
        "session": session_id,
        "from": ALICE_AGENT,
        "to": [BOB_AGENT, "principal:feishu:ou_alice", f"principal:{BOB}"],
        "on_behalf_of": "feishu:ou_alice",
        "type": "escalate",
        "class": "handshake",
        "ref": "qa-plan-adyen-attempt@v2#7",
        "text": "第 7 件是否算缺陷？",
        "position": "后端：不算缺陷",
        "options": options,
        "deadline": "2030-01-01T00:00:00+08:00",
        "autonomy": "L3",
        "transport": "session",
        "created_at": now_iso(),
    }


def test_escalate_notifies_generic_and_feishu_webhooks_once(tmp_path: Path):
    generic = FakeWebhook()
    feishu = FakeWebhook()
    try:
        with RelayHarness(tmp_path, webhooks=[generic.url], feishu_webhooks=[feishu.url], feishu_secret="s3cret") as h:
            tokens = issue_all(h.db_path)
            session_id = start_qa_session(h, tokens)

            verdict = asyncio.run(client.send_message(h.url, tokens["alice_bot"], _escalate(session_id, "esc-1")))
            assert verdict["accepted"] is True

            bodies = generic.wait_for(1)
            assert len(bodies) == 1
            assert bodies[0]["event"] == "escalate"
            assert bodies[0]["session"] == session_id
            assert bodies[0]["message"]["id"] == "esc-1"

            fbodies = feishu.wait_for(1)
            assert len(fbodies) == 1
            body = fbodies[0]
            assert body["msg_type"] == "text"
            assert "【Pact 升级】" in body["content"]["text"]
            assert "选项 1：不算缺陷（建议）" in body["content"]["text"]
            # 启用签名时附带 timestamp 与 sign
            assert body["sign"] == feishu_sign(int(body["timestamp"]), "s3cret")

            # 被拒收的升级（没有建议选项）不触发通知
            rejected = asyncio.run(client.send_message(h.url, tokens["alice_bot"], _escalate(session_id, "esc-2", recommended=False)))
            assert rejected["accepted"] is False
            time.sleep(0.3)
            assert len(generic.bodies()) == 1
            assert len(feishu.bodies()) == 1
    finally:
        generic.close()
        feishu.close()


def test_failed_webhook_does_not_block_delivery(tmp_path: Path):
    # 指向没有服务的端口：通知失败，但消息仍然转发给对方 bot
    with RelayHarness(tmp_path, webhooks=["http://127.0.0.1:9/hook"]) as h:
        tokens = issue_all(h.db_path)
        session_id = start_qa_session(h, tokens)

        async def scenario() -> list:
            received: list[dict] = []
            stop = asyncio.Event()
            listener = asyncio.create_task(client.listen(h.url, tokens["bob_bot"], received.append, stop=stop, log=lambda _: None))
            await asyncio.sleep(0.3)
            verdict = await client.send_message(h.url, tokens["alice_bot"], _escalate(session_id, "esc-3"))
            assert verdict["accepted"] is True
            for _ in range(50):
                if received:
                    break
                await asyncio.sleep(0.05)
            stop.set()
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)
            return received

        received = asyncio.run(scenario())
        assert [f["message"]["id"] for f in received if f["kind"] == "message"] == ["esc-3"]


def test_feishu_body_matches_public_text_format_and_signing_algorithm():
    event = {
        "event": "ttl_expired",
        "session": "sess-x",
        "pending_cleanup": [{"id": "trg-1", "owner": "bot:alice-backend", "undo": "uat.trigger.drop"}],
    }
    body = feishu_body(event)
    assert body == {"msg_type": "text", "content": {"text": "【Pact 超时】会话 sess-x 已进入 closing，待回滚：trg-1"}}
    assert "sign" not in body

    signed = feishu_body(event, secret="abc", now=1700000000)
    assert signed["timestamp"] == "1700000000"
    expected = base64.b64encode(
        hmac.new(b"1700000000\nabc", b"", digestmod=hashlib.sha256).digest()
    ).decode("ascii")
    assert signed["sign"] == expected
    assert feishu_text({"event": "other", "session": "s"}) == "【Pact】other：会话 s"
