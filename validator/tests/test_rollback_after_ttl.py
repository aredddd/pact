"""SPEC 第 6 节：会话超时后，owner 的回滚动作仍可发出；其它动作不行。"""


def _expire(case):
    case.session["expires_at"] = "2026-12-02T18:00:00+08:00"


def test_pending_rollback_allowed_after_ttl(case):
    _expire(case)
    for item in case.session["cleanup"]:
        if item["id"] == "trg-pmx-attempt-1to2":
            item["done"] = False
    # m04 是 alice 对 trg-pmx-attempt-1to2 的回滚（undo 为 uat.trigger.drop），超时后仍允许
    assert case.verdict("m04").accepted


def test_rollback_of_completed_cleanup_rejected_after_ttl(case):
    _expire(case)
    # 示例中该条目已经 done，超时后再次回滚不再豁免
    reasons = "；".join(case.verdict("m04").reasons)
    assert "超过时限" in reasons


def test_non_rollback_action_rejected_after_ttl_even_with_pending_cleanup(case):
    _expire(case)
    for item in case.session["cleanup"]:
        item["done"] = False
    # m02 是 create 动作，不是回滚，超时后仍然拒收
    assert "超过时限" in "；".join(case.verdict("m02").reasons)
