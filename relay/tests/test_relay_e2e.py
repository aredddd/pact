"""端到端：本机起中继，alice-backend 与 bob-qa 两个客户端跑完 examples/qa-session。

登记、签署、裁决、导出都走命令行入口（pact_relay.cli.main）；消息的收发和监听走客户端库。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from pact_relay import client
from pact_relay.cli import main
from pact_relay.store import Store

from relay_test_support import (
    ALICE,
    ALICE_AGENT,
    BOB,
    BOB_AGENT,
    EXAMPLE,
    RelayHarness,
    example,
    issue_all,
    qa_session,
    qa_trust_records,
    set_trust,
    write_json,
)


async def _play(url: str, tokens: dict[str, str], messages: list[dict]) -> tuple[dict, dict]:
    received: dict[str, list[dict]] = {name: [] for name in tokens}
    stop = asyncio.Event()
    listeners = [
        asyncio.create_task(client.listen(url, tokens[name], received[name].append, stop=stop, log=lambda _: None))
        for name in tokens
    ]
    await asyncio.sleep(0.3)  # 等待各监听连接就绪

    owner_of = {ALICE_AGENT: tokens["alice_bot"], BOB_AGENT: tokens["bob_bot"]}
    verdicts: dict[str, dict] = {}
    for msg in messages:
        verdicts[msg["id"]] = await client.send_message(url, owner_of[msg["from"]], msg)
        if msg["type"] == "escalate":
            # 两位主人裁决在升级之后、关闭之前：裁决让会话从 paused 回到 running
            verdicts["decide"] = await client.decide(url, tokens["alice_owner"], msg["id"], 1)
    await asyncio.sleep(0.5)  # 等待推送送达
    stop.set()
    for task in listeners:
        task.cancel()
    await asyncio.gather(*listeners, return_exceptions=True)
    return verdicts, received


def _ids(frames: list[dict]) -> set[str]:
    return {frame["message"]["id"] for frame in frames if frame["kind"] == "message"}


def test_qa_session_runs_end_to_end(tmp_path: Path, capsys):
    with RelayHarness(tmp_path) as harness:
        tokens = issue_all(harness.db_path)
        url = harness.url

        # 1. 名片与授权书（命令行登记）
        card_alice = {
            "pact": "0", "agent": ALICE_AGENT, "principal": ALICE, "runtime": "claude-code",
            "can_answer": ["api"], "can_do": ["uat.trigger.create"],
            "endpoints": [{"transport": "session", "address": "relay"}],
        }
        card_bob = dict(card_alice, agent=BOB_AGENT, principal=BOB, runtime="codex")
        assert main(["register", "card", write_json(tmp_path / "card-a.json", card_alice), "--relay", url, "--token", tokens["alice_bot"]]) == 0
        assert main(["register", "card", write_json(tmp_path / "card-b.json", card_bob), "--relay", url, "--token", tokens["bob_bot"]]) == 0
        assert main(["register", "mandate", str(EXAMPLE / "mandate-alice-backend.json"), "--relay", url, "--token", tokens["alice_bot"]]) == 0
        assert main(["register", "mandate", str(EXAMPLE / "mandate-bob-qa.json"), "--relay", url, "--token", tokens["bob_bot"]]) == 0

        # 2. 主人确认信任等级（示例信任记录全部为 L3）
        set_trust(tmp_path, qa_trust_records())

        # 3. bob-qa 登记会话；两位主人分别用自己的令牌签署
        session = qa_session()
        session_path = write_json(tmp_path / "session.json", session)
        assert main(["register", "session", session_path, "--relay", url, "--token", tokens["bob_bot"]]) == 0
        assert harness.session_state(session["id"]) == "proposed"
        assert main(["sign", "session", session["id"], "--relay", url, "--token", tokens["alice_owner"]]) == 0
        assert harness.session_state(session["id"]) == "proposed"
        assert main(["sign", "session", session["id"], "--relay", url, "--token", tokens["bob_owner"]]) == 0
        assert harness.session_state(session["id"]) == "running"

        # 4. 两个 bot 对话：m01 至 m09 原样发送，第 9 条升级后由两位主人裁决，m11 关闭
        messages = [m for m in example("messages.json") if m["id"] != "m10"]
        verdicts, received = asyncio.run(_play(url, tokens, messages))

        rejected = {mid: v["reasons"] for mid, v in verdicts.items() if not v["accepted"]}
        assert rejected == {}
        assert verdicts["decide"]["accepted"] is True
        assert verdicts["decide"]["effective"] == "L0"
        assert harness.session_state(session["id"]) == "closed"

        # 5. 路由：各收件方只收到发给自己的消息
        decide_id = verdicts["decide"]["message_id"]
        assert _ids(received["bob_bot"]) == {"m02", "m04", "m05", "m07", "m09", decide_id}
        assert _ids(received["alice_bot"]) == {"m01", "m03", "m06", "m08", "m11", decide_id}
        assert _ids(received["alice_owner"]) == {"m09"}
        assert _ids(received["bob_owner"]) == {"m09"}
        assert harness.count("SELECT COUNT(*) FROM outbox WHERE acked = 0") == 0

        # 6. 会话关闭后不再接受消息
        late = dict(messages[2], id="late-1", created_at="2026-12-06T10:00:00+08:00")
        late_verdict = asyncio.run(client.send_message(url, tokens["bob_bot"], late))
        assert late_verdict["accepted"] is False
        assert "会话已关闭" in "；".join(late_verdict["reasons"])

        # 7. 导出为 SPEC 10.2 节目录结构
        export_dir = tmp_path / "export"
        assert main(["export", session["id"], str(export_dir), "--data-dir", str(tmp_path)]) == 0
        capsys.readouterr()
        exported = json.loads((export_dir / "session.yaml").read_text(encoding="utf-8"))
        assert exported["state"] == "closed"
        logs = sorted(p.name for p in (export_dir / "log").glob("*.yaml"))
        assert len(logs) == 12  # 11 条通过的消息（含裁决）+ 1 条关闭后被拒的消息
        assert logs[0] == "0001-bot-bob-qa-request_action.yaml"
        cleanup = json.loads((export_dir / "cleanup.yaml").read_text(encoding="utf-8"))
        assert all(item["done"] for item in cleanup)
        assert (export_dir / "contracts").is_dir() and (export_dir / "evidence").is_dir()


def test_cli_send_prints_verdict_and_exit_code(tmp_path: Path, capsys):
    with RelayHarness(tmp_path) as harness:
        tokens = issue_all(harness.db_path)
        url = harness.url
        # 未登记会话：会话不存在，拒收，退出码 1
        msg = example("messages.json")[0]
        code = main(["send", write_json(tmp_path / "m.json", msg), "--relay", url, "--token", tokens["bob_bot"]])
        out = capsys.readouterr().out
        assert code == 1
        assert out.startswith("拒收 m01 request_action：")


def test_cli_requires_token(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("PACT_RELAY_TOKEN", raising=False)
    msg_file = tmp_path / "m.json"
    msg_file.write_text("{}", encoding="utf-8")
    try:
        main(["send", str(msg_file), "--relay", "ws://127.0.0.1:1"])
    except SystemExit as exc:
        assert "缺少令牌" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("缺少令牌时应退出")


def test_store_contains_rejected_and_accepted_rows(tmp_path: Path):
    with RelayHarness(tmp_path) as harness:
        tokens = issue_all(harness.db_path)
        asyncio.run(client.send_message(harness.url, tokens["bob_bot"], example("messages.json")[0]))
    probe = Store(tmp_path / "relay.sqlite3")
    rows = probe.db.execute("SELECT id, status FROM messages").fetchall()
    probe.close()
    assert [tuple(r) for r in rows] == [("m01", "rejected")]
