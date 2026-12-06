"""README 快速开始的步骤（同样用命令行入口执行）必须能跑通。"""

from pathlib import Path

from pact_relay.cli import main

from relay_test_support import EXAMPLE, REPO, RelayHarness, issue_all, set_trust

DEMO = REPO / "examples" / "relay-demo"


def test_quickstart_steps_run_with_demo_files(tmp_path: Path, capsys):
    with RelayHarness(tmp_path) as harness:
        tokens = issue_all(harness.db_path)
        url = harness.url
        # 主人确认：alice -> bob 的 handshake 与 fact 为 L3
        set_trust(
            tmp_path,
            [
                {"principal": "feishu:ou_alice", "peer": "feishu:ou_bob", "class": c, "level": "L3"}
                for c in ("handshake", "fact")
            ]
            + [
                {"principal": "feishu:ou_bob", "peer": "feishu:ou_alice", "class": c, "level": "L3"}
                for c in ("handshake", "fact")
            ],
        )
        assert main(["register", "mandate", str(EXAMPLE / "mandate-alice-backend.json"), "--relay", url, "--token", tokens["alice_bot"]]) == 0
        assert main(["register", "mandate", str(EXAMPLE / "mandate-bob-qa.json"), "--relay", url, "--token", tokens["bob_bot"]]) == 0
        assert main(["register", "session", str(DEMO / "session.json"), "--relay", url, "--token", tokens["bob_bot"]]) == 0
        assert main(["sign", "session", "sess-relay-demo", "--relay", url, "--token", tokens["alice_owner"]]) == 0
        assert main(["sign", "session", "sess-relay-demo", "--relay", url, "--token", tokens["bob_owner"]]) == 0
        capsys.readouterr()
        assert main(["send", str(DEMO / "message-alice.json"), "--relay", url, "--token", tokens["alice_bot"]]) == 0
        out = capsys.readouterr().out
        assert out.startswith("通过 relay-demo-1 inform，有效自主度 L3")
        assert main(["export", "sess-relay-demo", str(tmp_path / "out"), "--data-dir", str(tmp_path)]) == 0
        assert (tmp_path / "out" / "log" / "0001-bot-alice-backend-inform.yaml").exists()
