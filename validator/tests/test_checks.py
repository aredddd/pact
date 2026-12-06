"""SPEC 第 12 节每条检查至少一个反例。"""

import copy
import json

import pytest

from pact_validate.cli import main
from conftest import EXAMPLE


def reject_text(v):
    return "；".join(v.reasons)


# ---- 1. 字段齐全、类型与类别 -------------------------------------------
def test_schema_violation_rejected(case):
    # 判断类消息的自主度只能是 L0 或 L1，L2 属于格式错误
    case.messages[0]["autonomy"] = "L2"
    case.messages[0]["type"] = "propose"
    case.messages[0]["class"] = "judgment"
    v = case.verdict("m01")
    assert not v.accepted
    assert "格式不合规" in reject_text(v)


def test_class_below_default_rejected(case):
    # inform 的默认类别是 fact，标成 handshake 属于降级
    case.message("m03")["class"] = "handshake"
    assert "低于" in reject_text(case.verdict("m03"))


def test_bot_cannot_send_decision(case):
    # bot 发 commit 定缺陷：decision 类只能由人发出，且 defect.verdict 命中 must_escalate
    case.messages.append(
        {
            "pact": "0", "id": "m12", "session": "sess-adyen-attempt-qa-6-7",
            "from": "bot:alice-backend", "to": ["bot:bob-qa"], "on_behalf_of": "feishu:ou_alice",
            "type": "commit", "class": "decision", "ref": "qa-plan-adyen-attempt@v2#7",
            "text": "第 7 件不算缺陷。", "action": {"name": "defect.verdict"},
            "autonomy": "L0", "transport": "session", "created_at": "2026-12-02T20:30:00+08:00",
        }
    )
    text = reject_text(case.verdict("m12"))
    assert "decision 类只能由主人发出" in text
    assert "must_escalate" in text


# ---- 2. 契约引用 -------------------------------------------------------
def test_unknown_contract_ref_rejected(case):
    case.message("m01")["ref"] = "other-plan@v1#1"
    assert "未声明的契约" in reject_text(case.verdict("m01"))


# ---- 3. 授权书签名与有效期 ---------------------------------------------
def test_unsigned_mandate_rejected(case):
    case.mandates["mandate-alice-backend-2026q4"]["signed_by"] = ""
    assert "未签名" in reject_text(case.verdict("m02"))


def test_expired_mandate_rejected(case):
    case.mandates["mandate-alice-backend-2026q4"]["expires_at"] = "2026-12-02T12:00:00+08:00"
    assert "有效期内" in reject_text(case.verdict("m02"))


def test_mandate_longer_than_90_days_rejected(case):
    case.mandates["mandate-bob-qa-2026q4"]["expires_at"] = "2027-12-31T23:59:59+08:00"
    assert all("超过 90 天" in reject_text(v) for v in case.run())


# ---- 4. 动作在 grants 与会话 scope 内，未命中 must_escalate -------------
def test_action_outside_account_scope_rejected(case):
    # 账号越出：m05 的账号改成会话之外的账号
    case.message("m05")["action"]["target"]["account"] = "app900/9999999"
    text = reject_text(case.verdict("m05"))
    assert "9999999" in text


def test_action_outside_env_scope_rejected(case):
    case.message("m01")["action"]["target"]["env"] = "uat-east/orders"
    text = reject_text(case.verdict("m01"))
    assert "uat-east/orders" in text


def test_action_not_in_session_scope_rejected(case):
    case.session["scope"]["actions"] = [a for a in case.session["scope"]["actions"] if a["action"] != "uat.trigger.create"]
    assert "不在会话范围内" in reject_text(case.verdict("m01"))


def test_action_not_in_grants_rejected(case):
    case.messages.append(
        {
            "pact": "0", "id": "m12", "session": "sess-adyen-attempt-qa-6-7",
            "from": "bot:bob-qa", "to": ["bot:alice-backend"], "on_behalf_of": "feishu:ou_bob",
            "type": "request_action", "class": "handshake", "ref": "qa-plan-adyen-attempt@v2#6",
            "text": "请执行未授权的动作。", "action": {"name": "uat.order.refund", "target": {"env": "uat-west/orders"}},
            "autonomy": "L3", "transport": "session", "created_at": "2026-12-02T18:14:00+08:00",
        }
    )
    assert "不在授权书" in reject_text(case.verdict("m12"))


def test_must_escalate_action_rejected(case):
    # 请求对方执行 defect.verdict：命中 must_escalate，必须改发 escalate
    case.messages.append(
        {
            "pact": "0", "id": "m12", "session": "sess-adyen-attempt-qa-6-7",
            "from": "bot:bob-qa", "to": ["bot:alice-backend"], "on_behalf_of": "feishu:ou_bob",
            "type": "request_action", "class": "handshake", "ref": "qa-plan-adyen-attempt@v2#7",
            "text": "请定缺陷。", "action": {"name": "defect.verdict", "target": {"env": "uat-west/orders"}},
            "autonomy": "L3", "transport": "session", "created_at": "2026-12-02T18:14:00+08:00",
        }
    )
    assert "must_escalate" in reject_text(case.verdict("m12"))


def test_wildcard_grant_covers_drop(case):
    # 正向对照：uat.trigger.* 覆盖 uat.trigger.drop
    assert case.verdict("m04").accepted


def test_session_timeout_blocks_new_action(case):
    case.session["expires_at"] = "2026-12-02T18:00:00+08:00"
    assert any("超过时限" in reject_text(v) for v in case.run() if v.message_id == "m02")


def test_session_external_message_capped_at_L1(clone, case):
    msg = {
        "pact": "0", "id": "x1", "session": None, "from": "bot:bob-qa", "to": ["bot:alice-backend"],
        "on_behalf_of": "feishu:ou_bob", "type": "inform", "class": "fact", "ref": "qa-plan-adyen-attempt@v2",
        "text": "会话外的通知。", "evidence": [{"kind": "none", "label": "order_id", "note": "示例"}],
        "autonomy": "L3", "transport": "feishu+human", "created_at": "2026-12-02T18:30:00+08:00",
    }
    case.messages.append(msg)
    # schema 已限制会话外消息只能声明 L0 或 L1
    assert "格式不合规" in reject_text(case.verdict("x1"))
    msg["autonomy"] = "L1"
    v = case.verdict("x1")
    assert v.accepted
    assert v.effective == "L1"


# ---- 5. 自主度 ---------------------------------------------------------
def test_declared_autonomy_above_trust_rejected(case):
    case.trust = [r for r in case.trust if not (r["class"] == "handshake" and r["principal"] == "feishu:ou_bob")]
    # m01 由 Bob 的 QA bot 发给 Alice 的后端 bot，声明 L3；缺少该组合的信任记录时默认 L1
    assert "高于有效自主度 L1" in reject_text(case.verdict("m01"))


def test_declared_autonomy_above_mandate_rejected(case):
    case.mandates["mandate-alice-backend-2026q4"]["grants"][0]["max_autonomy"] = "L1"
    assert "授权书动作上限" in reject_text(case.verdict("m02"))


def test_declared_autonomy_above_scope_rejected(case):
    for action in case.session["scope"]["actions"]:
        if action["action"] == "uat.trigger.drop":
            action["max_autonomy"] = "L2"
    case.message("m04")["autonomy"] = "L3"
    assert "会话范围动作上限" in reject_text(case.verdict("m04"))


def test_missing_trust_file_defaults_to_L1(case):
    case.trust = None
    # 未提供信任记录时不检查信任层，消息仍可通过
    assert case.verdict("m01").accepted


# ---- 6. 证据与披露 -----------------------------------------------------
def test_fact_without_evidence_rejected(case):
    case.message("m03")["evidence"] = []
    assert "必须附证据" in reject_text(case.verdict("m03"))


def test_unavailable_evidence_needs_reason(case):
    case.message("m03")["evidence"] = [{"kind": "none", "label": "order_id"}]
    assert "说明无法取证时必须写明原因" in reject_text(case.verdict("m03"))


def test_disclosure_deny_rejected(case):
    case.message("m03")["evidence"].append({"kind": "query", "label": "secret", "value": "token"})
    assert "命中授权书 deny" in reject_text(case.verdict("m03"))


def test_disclosure_not_in_allow_rejected(case):
    case.message("m03")["evidence"].append({"kind": "query", "label": "db_dump", "value": "x"})
    assert "不在授权书 allow 范围内" in reject_text(case.verdict("m03"))


# ---- 7. accept / object 与防附和 ---------------------------------------
def _accept(case, reason="", position="后端：改动面小"):
    case.messages.append(
        {
            "pact": "0", "id": "a1", "session": "sess-adyen-attempt-qa-6-7",
            "from": "bot:alice-backend", "to": ["bot:bob-qa"], "on_behalf_of": "feishu:ou_alice",
            "type": "accept", "class": "judgment", "ref": "qa-plan-adyen-attempt@v2#6",
            "in_reply_to": "m03", "text": "接受。", "reason": reason, "position": position,
            "autonomy": "L1", "transport": "session", "created_at": "2026-12-02T18:35:00+08:00",
        }
    )


def test_accept_without_reason_rejected(case):
    _accept(case, reason="")
    assert "必须写理由" in reject_text(case.verdict("a1"))


def test_accept_without_position_rejected(case):
    _accept(case, reason="范围清楚", position="")
    assert "position" in reject_text(case.verdict("a1"))


def test_echo_reason_only_warns(case):
    _accept(case, reason=case.message("m03")["text"])
    v = case.verdict("a1")
    assert v.accepted
    assert any("附和" in w for w in v.warnings)


# ---- 8. escalate 与 decide ---------------------------------------------
def test_escalate_without_recommendation_rejected(case):
    for option in case.message("m09")["options"]:
        option.pop("recommended", None)
    assert "建议选项" in reject_text(case.verdict("m09"))


def test_principal_cannot_send_non_decide(case):
    case.messages.append(
        {
            "pact": "0", "id": "p1", "session": "sess-adyen-attempt-qa-6-7",
            "from": "principal:feishu:ou_alice", "to": ["bot:bob-qa"], "on_behalf_of": "feishu:ou_alice",
            "type": "inform", "class": "fact", "ref": "qa-plan-adyen-attempt@v2#7",
            "text": "主人直接通知。", "evidence": [{"kind": "none", "label": "order_id", "note": "示例"}],
            "autonomy": "L0", "transport": "feishu+human", "created_at": "2026-12-02T20:20:00+08:00",
        }
    )
    assert "只有 decide" in reject_text(case.verdict("p1"))


# ---- 9. close 时 cleanup 全部回滚 -------------------------------------
def test_close_with_pending_cleanup_rejected(case):
    case.session["cleanup"][0]["done"] = False
    assert "未全部回滚" in reject_text(case.verdict("m11"))


# ---- 会话与消息级别 ----------------------------------------------------
def test_proposed_session_rejects_all(case):
    case.session["state"] = "proposed"
    assert all(not v.accepted for v in case.run())


def test_message_from_outside_participants_rejected(case):
    case.messages[0]["from"] = "bot:mallory"
    assert "没有授权书" in reject_text(case.verdict("m01"))


def test_on_behalf_mismatch_rejected(case):
    case.message("m02")["on_behalf_of"] = "feishu:ou_bob"
    assert "on_behalf_of" in reject_text(case.verdict("m02"))


def test_duplicate_message_id_rejected(case):
    case.messages.append(copy.deepcopy(case.messages[0]))
    assert "id 重复" in reject_text(case.run()[-1])


# ---- CLI ---------------------------------------------------------------
def test_cli_nonzero_when_rejected(tmp_path, case):
    case.message("m03")["evidence"] = []
    msgs = tmp_path / "messages.json"
    msgs.write_text(json.dumps(case.messages, ensure_ascii=False), encoding="utf-8")
    code = main(
        [
            "--session", str(EXAMPLE / "session.json"),
            "--mandate", str(EXAMPLE / "mandate-alice-backend.json"), str(EXAMPLE / "mandate-bob-qa.json"),
            "--messages", str(msgs),
            "--trust", str(EXAMPLE / "trust.json"),
        ]
    )
    assert code == 1


def test_cli_exits_2_on_bad_session(tmp_path):
    bad = tmp_path / "session.json"
    bad.write_text('{"pact": "0"}', encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        main(
            [
                "--session", str(bad),
                "--mandate", str(EXAMPLE / "mandate-alice-backend.json"),
                "--messages", str(EXAMPLE / "messages.json"),
            ]
        )
    assert "格式不合规" in str(exc.value)
