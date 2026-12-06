"""中继行为的集成测试：真实 WebSocket，覆盖越权、冒充、未签齐、离线补发、升级、撤回、TTL。"""

from __future__ import annotations

import asyncio
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from pact_relay import client
from pact_relay.cli import main

from relay_test_support import (
    ALICE,
    ALICE_AGENT,
    BOB,
    BOB_AGENT,
    RelayHarness,
    issue_all,
    load_example,
    now_iso,
    qa_session,
    start_qa_session,
)

REF = "qa-plan-adyen-attempt@v2#6"
REF_7 = "qa-plan-adyen-attempt@v2#7"


@pytest.fixture
def harness(tmp_path: Path):
    with RelayHarness(tmp_path, ttl_interval=0.1) as h:
        yield h


def _inform(session_id: str, sender: str, recipient: str, principal: str, *, ref: str = REF, autonomy: str = "L3") -> dict[str, Any]:
    return {
        "pact": "0",
        "id": f"msg-{uuid.uuid4().hex[:12]}",
        "session": session_id,
        "from": sender,
        "to": [recipient],
        "on_behalf_of": principal,
        "type": "inform",
        "class": "fact",
        "ref": ref,
        "text": "第 6 件测完。",
        "evidence": [{"kind": "order_id", "label": "order_id", "value": "ORD-1001"}],
        "autonomy": autonomy,
        "transport": "session",
        "created_at": now_iso(),
    }


def _send(h: RelayHarness, token: str, msg: dict[str, Any]) -> dict[str, Any]:
    return asyncio.run(client.send_message(h.url, token, msg))


def _outbox_for(h: RelayHarness, recipient: str) -> int:
    return h.count("SELECT COUNT(*) FROM outbox WHERE recipient = ?", (recipient,))


def test_bad_token_is_refused(harness: RelayHarness):
    async def attempt() -> None:
        async with client.RelayConnection(harness.url, "pr_not-a-real-token"):
            pass

    with pytest.raises(client.AuthError):
        asyncio.run(attempt())


def test_identity_spoofing_is_rejected_and_not_forwarded(harness: RelayHarness):
    tokens = issue_all(harness.db_path)
    session_id = start_qa_session(harness, tokens)

    # bob 的令牌却声称是 alice-backend 发出的
    spoof = _inform(session_id, ALICE_AGENT, BOB_AGENT, ALICE)
    verdict = _send(harness, tokens["bob_bot"], spoof)
    assert verdict["accepted"] is False
    assert "身份冒充" in "；".join(verdict["reasons"])
    assert _outbox_for(harness, BOB_AGENT) == 0

    # 冒充主人：from 正确，但 on_behalf_of 写成别人
    wrong_owner = _inform(session_id, BOB_AGENT, ALICE_AGENT, ALICE)
    verdict = _send(harness, tokens["bob_bot"], wrong_owner)
    assert verdict["accepted"] is False
    assert "on_behalf_of" in "；".join(verdict["reasons"])
    assert _outbox_for(harness, ALICE_AGENT) == 0

    # 被拒的消息仍然落库
    assert harness.count("SELECT COUNT(*) FROM messages WHERE status = 'rejected'") == 2


def test_out_of_grant_request_is_rejected_and_not_forwarded(harness: RelayHarness):
    tokens = issue_all(harness.db_path)
    session_id = start_qa_session(harness, tokens)
    request = {
        "pact": "0",
        "id": "over-1",
        "session": session_id,
        "from": BOB_AGENT,
        "to": [ALICE_AGENT],
        "on_behalf_of": BOB,
        "type": "request_action",
        "class": "handshake",
        "ref": REF,
        "text": "请执行未授权的动作。",
        "action": {"name": "uat.db.write", "target": {"env": "uat-west/orders", "account": "app900/1000001"}},
        "autonomy": "L3",
        "transport": "session",
        "created_at": now_iso(),
    }
    verdict = _send(harness, tokens["bob_bot"], request)
    assert verdict["accepted"] is False
    text = "；".join(verdict["reasons"])
    assert "不在授权书" in text or "不在会话范围内" in text
    assert _outbox_for(harness, ALICE_AGENT) == 0


def test_unsigned_session_refuses_l3_messages(harness: RelayHarness):
    tokens = issue_all(harness.db_path)
    session_id = start_qa_session(harness, tokens, sign=False)
    # 只有 alice 的主人签了
    asyncio.run(client.sign_session(harness.url, tokens["alice_owner"], session_id))
    assert harness.session_state(session_id) == "proposed"

    verdict = _send(harness, tokens["bob_bot"], _inform(session_id, BOB_AGENT, ALICE_AGENT, BOB))
    assert verdict["accepted"] is False
    assert "会话状态为 proposed" in "；".join(verdict["reasons"])

    # 签齐之后才进入 running，同一条消息即可通过
    asyncio.run(client.sign_session(harness.url, tokens["bob_owner"], session_id))
    assert harness.session_state(session_id) == "running"
    verdict = _send(harness, tokens["bob_bot"], _inform(session_id, BOB_AGENT, ALICE_AGENT, BOB))
    assert verdict["accepted"] is True


def test_recipient_outside_session_is_rejected(harness: RelayHarness):
    tokens = issue_all(harness.db_path)
    session_id = start_qa_session(harness, tokens)
    msg = _inform(session_id, BOB_AGENT, "bot:mallory", BOB)
    verdict = _send(harness, tokens["bob_bot"], msg)
    assert verdict["accepted"] is False
    assert "不是本会话参与者" in "；".join(verdict["reasons"])


def test_offline_messages_are_replayed_once_after_ack(harness: RelayHarness):
    tokens = issue_all(harness.db_path)
    session_id = start_qa_session(harness, tokens)

    # bob 不在线时 alice 发两条
    first = _inform(session_id, ALICE_AGENT, BOB_AGENT, ALICE)
    second = _inform(session_id, ALICE_AGENT, BOB_AGENT, ALICE)
    assert _send(harness, tokens["alice_bot"], first)["accepted"] is True
    assert _send(harness, tokens["alice_bot"], second)["accepted"] is True
    assert harness.count("SELECT COUNT(*) FROM outbox WHERE recipient = ? AND acked = 0", (BOB_AGENT,)) == 2

    received: list[dict[str, Any]] = []

    async def listen_briefly() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(client.listen(harness.url, tokens["bob_bot"], received.append, stop=stop, log=lambda _: None))
        for _ in range(50):
            if len(received) >= 2:
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)  # 让最后一条的 ack 先发出
        stop.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(listen_briefly())
    assert [f["message"]["id"] for f in received] == [first["id"], second["id"]]
    assert harness.count("SELECT COUNT(*) FROM outbox WHERE recipient = ? AND acked = 0", (BOB_AGENT,)) == 0

    # 再次上线不会重复补发
    received.clear()
    asyncio.run(listen_briefly())
    assert received == []


def test_escalation_pauses_session_blocks_its_actions_and_decide_resumes(harness: RelayHarness):
    tokens = issue_all(harness.db_path)
    session_id = start_qa_session(harness, tokens)

    escalate = {
        "pact": "0",
        "id": "esc-1",
        "session": session_id,
        "from": ALICE_AGENT,
        "to": [BOB_AGENT, f"principal:{ALICE}", f"principal:{BOB}"],
        "on_behalf_of": ALICE,
        "type": "escalate",
        "class": "handshake",
        "ref": REF_7,
        "text": "第 7 件是否算缺陷？",
        "position": "后端：不算缺陷",
        "options": [{"label": "不算缺陷", "recommended": True}, {"label": "算缺陷"}],
        "deadline": "2030-01-01T00:00:00+08:00",
        "autonomy": "L3",
        "transport": "session",
        "created_at": now_iso(),
    }
    assert _send(harness, tokens["alice_bot"], escalate)["accepted"] is True
    assert harness.session_state(session_id) == "paused"

    # 涉及被升级条目的动作必须暂停
    blocked = {
        "pact": "0", "id": "act-7", "session": session_id, "from": BOB_AGENT, "to": [ALICE_AGENT], "on_behalf_of": BOB,
        "type": "request_action", "class": "handshake", "ref": REF_7, "text": "请加触发器。",
        "action": {"name": "uat.trigger.create", "target": {"env": "uat-west/orders", "account": "app900/1000001"}},
        "autonomy": "L3", "transport": "session", "created_at": now_iso(),
    }
    verdict = _send(harness, tokens["bob_bot"], blocked)
    assert verdict["accepted"] is False
    assert "升级待决" in "；".join(verdict["reasons"])

    # 无关条目的握手仍可继续
    assert _send(harness, tokens["bob_bot"], _inform(session_id, BOB_AGENT, ALICE_AGENT, BOB, ref=REF))["accepted"] is True

    # 不回复待决升级的 decide 被拒
    bogus = client.build_decide(escalate, ALICE, 1)
    bogus["in_reply_to"] = "no-such-escalation"
    verdict = _send(harness, tokens["alice_owner"], bogus)
    assert verdict["accepted"] is False
    assert "decide 必须回复" in "；".join(verdict["reasons"])

    # 主人裁决后恢复 running
    verdict = asyncio.run(client.decide(harness.url, tokens["alice_owner"], "esc-1", 1))
    assert verdict["accepted"] is True
    assert harness.session_state(session_id) == "running"


def test_revoke_by_author_downgrades_trust_and_blocks_l3_until_restored(harness: RelayHarness):
    tokens = issue_all(harness.db_path)
    session_id = start_qa_session(harness, tokens)
    original = _inform(session_id, ALICE_AGENT, BOB_AGENT, ALICE)
    assert _send(harness, tokens["alice_bot"], original)["accepted"] is True

    revoke = {
        "pact": "0", "id": "rev-1", "session": session_id, "from": BOB_AGENT, "to": [ALICE_AGENT], "on_behalf_of": BOB,
        "type": "revoke", "class": "handshake", "ref": REF, "text": "撤回", "in_reply_to": original["id"],
        "autonomy": "L3", "transport": "session", "created_at": now_iso(),
    }
    verdict = _send(harness, tokens["bob_bot"], revoke)
    assert verdict["accepted"] is False
    assert "只能撤回或纠正自己发出的消息" in "；".join(verdict["reasons"])

    revoke["id"], revoke["from"], revoke["on_behalf_of"], revoke["to"] = "rev-2", ALICE_AGENT, ALICE, [BOB_AGENT]
    assert _send(harness, tokens["alice_bot"], revoke)["accepted"] is True

    records = asyncio.run(client.trust_records(harness.url, tokens["alice_owner"]))
    fact = next(r for r in records if r["class"] == "fact" and r["peer"] == BOB)
    assert fact["level"] == "L2"
    assert fact["revoked"] == 1

    # 降级后再声明 L3 的 fact 被拒
    verdict = _send(harness, tokens["alice_bot"], _inform(session_id, ALICE_AGENT, BOB_AGENT, ALICE))
    assert verdict["accepted"] is False
    assert "信任记录" in "；".join(verdict["reasons"])


def test_ttl_expiry_enters_closing_notifies_owner_and_allows_rollback_only(harness: RelayHarness):
    tokens = issue_all(harness.db_path)
    session = qa_session(expires_at=now_iso(2))
    session["created_at"] = now_iso()
    session_id = start_qa_session(harness, tokens, session=session)
    assert harness.session_state(session_id) == "running"

    received: list[dict[str, Any]] = []

    async def scenario() -> None:
        stop = asyncio.Event()
        listener = asyncio.create_task(client.listen(harness.url, tokens["alice_bot"], received.append, stop=stop, log=lambda _: None))
        try:
            await asyncio.sleep(3.0)  # 超过 2 秒的有效期，TTL 检查每 0.1 秒一次
        finally:
            stop.set()
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)

    asyncio.run(scenario())
    assert harness.session_state(session_id) == "closing"
    notices = [f for f in received if f["kind"] == "notice"]
    assert notices and notices[0]["event"] == "ttl_expired"
    assert {item["id"] for item in notices[0]["pending_cleanup"]} == {"trg-pmx-attempt-1to2", "trg-stripe-third-order-id"}

    # closing 中新的动作（非回滚）被拒
    request = {
        "pact": "0", "id": "late-req", "session": session_id, "from": BOB_AGENT, "to": [ALICE_AGENT], "on_behalf_of": BOB,
        "type": "request_action", "class": "handshake", "ref": REF, "text": "再来一个触发器。",
        "action": {"name": "uat.trigger.create", "target": {"env": "uat-west/orders", "account": "app900/1000001"}},
        "autonomy": "L3", "transport": "session", "created_at": now_iso(),
    }
    verdict = _send(harness, tokens["bob_bot"], request)
    assert verdict["accepted"] is False
    assert "closing" in "；".join(verdict["reasons"])

    # owner 的回滚动作在超时后仍然被接受，全部回滚完成后会话自动进入 closed
    for cleanup_id, undo_name in [("trg-pmx-attempt-1to2", "uat.trigger.drop"), ("trg-stripe-third-order-id", "uat.trigger.drop")]:
        rollback = {
            "pact": "0", "id": f"rb-{cleanup_id}", "session": session_id, "from": ALICE_AGENT, "to": [BOB_AGENT],
            "on_behalf_of": ALICE, "type": "action_done", "class": "handshake", "ref": REF, "text": "已回滚。",
            "action": {"name": undo_name, "target": {"env": "uat-west/orders", "account": "app900/1000001"},
                       "params": {"cleanup_id": cleanup_id}},
            "evidence": [{"kind": "query", "label": "error_log", "note": "SHOW TRIGGERS 结果"}],
            "autonomy": "L3", "transport": "session", "created_at": now_iso(),
        }
        verdict = _send(harness, tokens["alice_bot"], rollback)
        assert verdict["accepted"] is True, verdict
    assert harness.session_state(session_id) == "closed"


def test_unsigned_session_expires_into_cancelled(harness: RelayHarness):
    tokens = issue_all(harness.db_path)
    session = qa_session(expires_at=now_iso(1))
    session["created_at"] = now_iso()
    start_qa_session(harness, tokens, session=session, sign=False)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and harness.session_state(session["id"]) != "cancelled":
        time.sleep(0.05)
    assert harness.session_state(session["id"]) == "cancelled"


def test_register_requires_matching_identity(harness: RelayHarness):
    tokens = issue_all(harness.db_path)
    with pytest.raises(client.ClientError) as exc:
        asyncio.run(client.register(harness.url, tokens["bob_bot"], "mandate", load_example("mandate-alice-backend.json")))
    assert "必须与令牌一致" in str(exc.value)


def test_cli_trust_shows_records_and_suggestion(harness: RelayHarness, capsys):
    tokens = issue_all(harness.db_path)
    start_qa_session(harness, tokens)
    assert main(["trust", "--relay", harness.url, "--token", tokens["alice_owner"]]) == 0
    out = capsys.readouterr().out
    assert "feishu:ou_alice -> feishu:ou_bob" in out
    assert "等级 L3" in out
