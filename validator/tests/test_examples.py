"""示例会话必须全部通过，且 CLI 返回 0。"""

from pact_validate.cli import main

from conftest import EXAMPLE


def test_example_messages_all_accepted(case):
    verdicts = case.run()
    rejected = [(v.message_id, v.reasons) for v in verdicts if not v.accepted]
    assert rejected == []
    assert len(verdicts) == 11


def test_example_effective_autonomy(case):
    by_id = {v.message_id: v for v in case.run()}
    assert by_id["m01"].effective == "L3"
    assert by_id["m10"].effective == "L0"


def test_cli_returns_zero_on_example(capsys):
    code = main(
        [
            "--session", str(EXAMPLE / "session.json"),
            "--mandate", str(EXAMPLE / "mandate-alice-backend.json"), str(EXAMPLE / "mandate-bob-qa.json"),
            "--messages", str(EXAMPLE / "messages.json"),
            "--trust", str(EXAMPLE / "trust.json"),
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "拒收 0 条" in out
