"""信任记录的计数与升降级建议（SPEC 第 8 节）。"""

from pact_relay import trust


def _record(level="L1", streak=0, sent=0, edited=0):
    rec = trust.new_record("feishu:ou_a", "feishu:ou_b", "fact")
    rec.update(level=level, streak=streak, sent=sent, edited=edited)
    return rec


def test_new_combination_defaults_to_L1_and_counts_streak():
    rec = trust.record_sent(trust.new_record("feishu:ou_a", "feishu:ou_b", "fact"))
    assert rec["level"] == "L1"
    assert rec["streak"] == 1 and rec["sent"] == 1


def test_correction_downgrades_one_level_and_clears_streak_but_not_below_L1():
    rec = _record(level="L3", streak=25, sent=25)
    trust.record_correction(rec, "revoked")
    assert rec["level"] == "L2" and rec["streak"] == 0 and rec["revoked"] == 1
    trust.record_correction(rec, "edited")
    assert rec["level"] == "L1" and rec["edited"] == 1
    trust.record_correction(rec, "edited")
    assert rec["level"] == "L1"


def test_suggestion_after_twenty_clean_sends_only():
    assert trust.suggestion(_record(level="L1", streak=19, sent=19)) is None
    text = trust.suggestion(_record(level="L1", streak=20, sent=20))
    assert text is not None and "L2" in text and "主人确认" in text
    assert trust.suggestion(_record(level="L3", streak=50, sent=50)) is None


def test_suggestion_withheld_when_edit_rate_too_high():
    # 修改率 10%，超过 5% 上限
    assert trust.suggestion(_record(level="L2", streak=20, sent=40, edited=4)) is None
