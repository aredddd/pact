"""Pact v0 校验器核心：按 SPEC.md 第 12 节的检查清单逐条判定消息。

输入是一个会话、若干授权书、一组消息（可选信任记录），输出每条消息的
通过或拒收结论。所有规则都在这里实现，CLI 只负责读文件和打印。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import jsonschema

# 自主度从低到高排序：L0 人来决定，L3 bot 对 bot
AUTONOMY_RANK = {"L0": 0, "L1": 1, "L2": 2, "L3": 3}

# 消息类别的排序。SPEC 第 4 节要求 class 不得低于默认值，
# 这里按 handshake < fact < judgment < decision 排序（v0 规范未写明，见 SPEC 第 4 节的补充说明）。
CLASS_RANK = {"handshake": 0, "fact": 1, "judgment": 2, "decision": 3}

# SPEC 第 4 节：每种消息类型的默认类别
DEFAULT_CLASS = {
    "propose": "judgment",
    "ask": "fact",
    "answer": "fact",
    "request_action": "handshake",
    "action_done": "handshake",
    "inform": "fact",
    "object": "judgment",
    "accept": "judgment",
    "commit": "decision",
    "escalate": "handshake",
    "decide": "decision",
    "revoke": "handshake",
    "close": "handshake",
}

# SPEC 第 5 节：消息类别的自主度上限
CLASS_CAP = {"decision": "L0", "judgment": "L1", "fact": "L3", "handshake": "L3"}

# 必须附证据的消息类型（SPEC 第 12 节第 6 条；action_done 按 schema 也要求证据）
EVIDENCE_REQUIRED_TYPES = {"answer", "inform", "action_done"}

# SPEC 第 5 节：会话外消息的自主度上限
SESSION_EXTERNAL_CAP = "L1"

# SPEC 第 3.2 节：授权书有效期默认不超过 90 天
MAX_MANDATE_DAYS = 90

# 对会话超时后仍可发出的消息类型（非动作类）不做限制；动作类要求在超时前发出
ACTION_TYPES = {"request_action", "action_done"}

# 信任记录缺失时的保守默认等级（SPEC 第 8 节未规定初始值，v0 取 L1）
DEFAULT_TRUST_LEVEL = "L1"


def parse_time(value: str) -> datetime:
    """解析 RFC 3339 时间，兼容结尾的 Z。"""
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text)


def pattern_matches(pattern: str, name: str) -> bool:
    """动作名匹配：支持末尾通配，如 uat.trigger.* 匹配 uat.trigger.create。"""
    if pattern == "*":
        return True
    if pattern.endswith(".*"):
        return name.startswith(pattern[:-1])
    return pattern == name


def _lower_cap(a: str | None, b: str) -> str:
    """取两个自主度中较低的一个。"""
    if a is None:
        return b
    return a if AUTONOMY_RANK[a] <= AUTONOMY_RANK[b] else b


@dataclass
class Verdict:
    """单条消息的判定结果。"""

    message_id: str
    msg_type: str
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    effective: str | None = None

    @property
    def accepted(self) -> bool:
        return not self.reasons

    def reject(self, reason: str) -> None:
        self.reasons.append(reason)


class Checker:
    """对一个会话的全部消息做校验。"""

    def __init__(
        self,
        session: dict[str, Any],
        mandates: dict[str, dict[str, Any]],
        messages: list[dict[str, Any]],
        trust: list[dict[str, Any]] | None = None,
    ) -> None:
        """参数：会话、授权书（按 id 索引）、消息列表（按到达顺序）、信任记录（None 表示未提供）。"""
        self.session = session
        self.mandates = mandates
        self.messages = messages
        self.trust = trust
        self.participants = {p["agent"]: p for p in session.get("participants", [])}
        self.mandate_by_agent = {m["agent"]: m for m in mandates.values()}
        self.messages_by_id = {m["id"]: m for m in messages if isinstance(m, dict) and "id" in m}
        self.session_reasons = self._session_level_reasons()

    # ------------------------------------------------------------------
    # 会话级检查：问题会让每一条消息都被拒收
    # ------------------------------------------------------------------
    def _session_level_reasons(self) -> list[str]:
        reasons: list[str] = []
        state = self.session.get("state")
        if state in {"proposed", "cancelled"}:
            reasons.append(f"会话状态为 {state}，尚未开始或已取消，不接受消息")

        signed = {s["principal"] for s in self.session.get("signatures", [])}
        for p in self.session.get("participants", []):
            if p["principal"] not in signed:
                reasons.append(f"参与者 {p['principal']} 未签署会话")

            mandate = self.mandates.get(p["mandate"])
            if mandate is None:
                reasons.append(f"缺少参与者 {p['agent']} 的授权书 {p['mandate']}")
                continue
            if mandate.get("agent") != p["agent"] or mandate.get("principal") != p["principal"]:
                reasons.append(f"授权书 {mandate.get('id')} 与会话参与者 {p['agent']} 不一致")

            if not _mandate_within_limit(mandate):
                reasons.append(f"授权书 {mandate.get('id')} 有效期超过 {MAX_MANDATE_DAYS} 天")

        # 会话范围的每个动作，至少要被某个参与者的授权书覆盖（见 SPEC 第 3.4 节的补充说明）
        for scope_action in self.session.get("scope", {}).get("actions", []):
            name = scope_action["action"]
            if not any(
                _grants_cover(m, name)
                for m in self.mandates.values()
                if m.get("agent") in self.participants
            ):
                reasons.append(f"会话范围动作 {name} 没有任何参与者的授权书覆盖")
        return reasons

    # ------------------------------------------------------------------
    # 逐条检查
    # ------------------------------------------------------------------
    def run(self, schema_validator: jsonschema.Validator) -> list[Verdict]:
        """逐条判定，返回与消息一一对应的结论列表。"""
        verdicts: list[Verdict] = []
        seen_ids: set[str] = set()
        for index, msg in enumerate(self.messages):
            msg_id = msg.get("id", f"#{index + 1}") if isinstance(msg, dict) else f"#{index + 1}"
            msg_type = msg.get("type", "?") if isinstance(msg, dict) else "?"
            verdict = Verdict(message_id=str(msg_id), msg_type=str(msg_type))
            verdicts.append(verdict)
            verdict.reasons.extend(self.session_reasons)

            if not isinstance(msg, dict):
                verdict.reject("消息不是 JSON 对象")
                continue
            if msg_id in seen_ids:
                verdict.reject("消息 id 重复")
            seen_ids.add(msg_id)

            schema_errors = sorted(schema_validator.iter_errors(msg), key=lambda e: list(e.path))
            if schema_errors:
                verdict.reject("格式不合规：" + "；".join(_describe_schema_error(e) for e in schema_errors[:3]))
                continue

            self._check_message(msg, verdict)
        return verdicts

    def _check_message(self, msg: dict[str, Any], v: Verdict) -> None:
        sender = msg["from"]
        is_principal = sender.startswith("principal:")

        # 1. 会话归属
        if msg["session"] is not None and msg["session"] != self.session.get("id"):
            v.reject(f"消息所属会话 {msg['session']} 不是本会话")

        # 2. 发送方身份与类别
        sender_mandate: dict[str, Any] | None = None
        if is_principal:
            principal_id = sender[len("principal:") :]
            if msg["type"] != "decide":
                v.reject("只有 decide 可以由主人直接发出")
            if principal_id != msg["on_behalf_of"]:
                v.reject("发送的主人与 on_behalf_of 不一致")
            if principal_id not in {p["principal"] for p in self.session.get("participants", [])}:
                v.reject(f"主人 {principal_id} 不是本会话参与者")
        else:
            sender_mandate = self.mandate_by_agent.get(sender)
            if sender_mandate is None:
                v.reject(f"发送方 {sender} 没有授权书")
            else:
                if not sender_mandate.get("signed_by"):
                    v.reject(f"发送方授权书 {sender_mandate['id']} 未签名")
                if not _mandate_valid_at(sender_mandate, msg["created_at"]):
                    v.reject(f"发送方授权书 {sender_mandate['id']} 在消息时间不在有效期内")
                if msg["session"] is not None:
                    participant = self.participants.get(sender)
                    if participant is None:
                        v.reject(f"发送方 {sender} 不是本会话参与者")
                    elif participant["principal"] != msg["on_behalf_of"]:
                        v.reject("on_behalf_of 与会话中该 Agent 的主人不一致")
                elif sender_mandate.get("principal") != msg["on_behalf_of"]:
                    v.reject("on_behalf_of 与授权书的主人不一致")

        # 3. 类别不低于默认值；decision 类只能由人发出
        default = DEFAULT_CLASS.get(msg["type"], "handshake")
        if CLASS_RANK[msg["class"]] < CLASS_RANK[default]:
            v.reject(f"类别 {msg['class']} 低于 {msg['type']} 的默认类别 {default}")
        if msg["class"] == "decision" and not is_principal:
            v.reject("decision 类只能由主人发出，bot 不得以主人名义定结论")

        # 4. 契约引用
        if msg["session"] is not None:
            base = msg["ref"].split("#", 1)[0]
            declared = {c.split("#", 1)[0] for c in self.session.get("contracts", [])}
            if base not in declared:
                v.reject(f"ref {msg['ref']} 指向会话未声明的契约")

        # 5. 动作：授权书 grants、会话 scope、must_escalate
        action_cap: str | None = None
        scope_cap: str | None = None
        executors: list[dict[str, Any]] = []
        if "action" in msg:
            executors = self._executor_mandates(msg)
            action_cap, scope_cap = self._check_action(msg, executors, v)
        elif msg["type"] == "commit" and not is_principal:
            v.reject("commit 必须声明对应动作，以便按授权书校验")

        # 6. 会话超时：超时后不得发出新动作
        expires = self.session.get("expires_at")
        if (
            msg["type"] in ACTION_TYPES
            and "action" in msg
            and expires
            and parse_time(msg["created_at"]) > parse_time(expires)
            and not is_pending_rollback(self.session, msg)
        ):
            v.reject("会话已超过时限，不得再执行动作，临时改动应已回滚")

        # 7. 有效自主度 = 授权书、会话、信任、类别四者最小值；声明不得更高
        effective, source = self._effective_autonomy(msg, sender_mandate, action_cap, scope_cap)
        v.effective = effective
        if AUTONOMY_RANK[msg["autonomy"]] > AUTONOMY_RANK[effective]:
            v.reject(f"声明自主度 {msg['autonomy']} 高于有效自主度 {effective}（受限于{source}）")

        # 8. 证据与披露
        evidence = msg.get("evidence", [])
        if msg["type"] in EVIDENCE_REQUIRED_TYPES:
            if not evidence:
                v.reject(f"{msg['type']} 必须附证据，或在证据中说明无法取证")
            elif all(e["kind"] == "none" and not e.get("note") for e in evidence):
                v.reject("说明无法取证时必须写明原因")
        disclose_mandate = sender_mandate
        if disclose_mandate is not None:
            labels = [e["label"] for e in evidence] + list(msg.get("disclosure", []))
            for label in labels:
                if label in disclose_mandate["disclose"]["deny"]:
                    v.reject(f"披露标签 {label} 命中授权书 deny，不得发出")
                elif label not in disclose_mandate["disclose"]["allow"]:
                    v.reject(f"披露标签 {label} 不在授权书 allow 范围内")

        # 9. accept / object 的理由与立场；可疑理由只给警告
        if msg["type"] in {"accept", "object"}:
            if not str(msg.get("reason", "")).strip():
                v.reject(f"{msg['type']} 必须写理由")
            if not str(msg.get("position", "")).strip():
                v.reject(f"{msg['type']} 必须写明 position")
            ref_msg = self.messages_by_id.get(msg.get("in_reply_to", ""))
            if ref_msg and str(msg.get("reason", "")).strip() == str(ref_msg.get("text", "")).strip():
                v.warnings.append("理由与对方原话相同，可能是附和，请补充本方理由")

        # 10. escalate 的完整要求（SPEC 第 7 节）
        if msg["type"] == "escalate":
            options = msg.get("options", [])
            if not any(o.get("recommended") for o in options):
                v.reject("escalate 必须给出一个建议选项（recommended）")
            if not str(msg.get("position", "")).strip():
                v.reject("escalate 必须写明立场")
            if not msg.get("deadline"):
                v.reject("escalate 必须写明截止时间")

        # 11. close 时临时改动必须全部回滚
        if msg["type"] == "close":
            pending = [c["id"] for c in self.session.get("cleanup", []) if not c.get("done")]
            if pending:
                v.reject("close 时临时改动未全部回滚：" + "、".join(pending))

    # ------------------------------------------------------------------
    # 动作检查
    # ------------------------------------------------------------------
    def _executor_mandates(self, msg: dict[str, Any]) -> list[dict[str, Any]]:
        """动作的执行方：request_action 的接收方；action_done 和 commit 的发送方。"""
        if msg["type"] == "request_action":
            agents = [t for t in msg["to"] if t in self.mandate_by_agent]
            return [self.mandate_by_agent[a] for a in agents]
        if msg["from"] in self.mandate_by_agent:
            return [self.mandate_by_agent[msg["from"]]]
        return []

    def _check_action(
        self, msg: dict[str, Any], executors: list[dict[str, Any]], v: Verdict
    ) -> tuple[str | None, str | None]:
        """返回（授权书动作上限，会话动作上限），任一不通过则记入 v.reasons。"""
        name = msg["action"]["name"]
        target = msg["action"].get("target", {})
        params = msg["action"].get("params", {})
        caps: list[str] = []

        for mandate in executors:
            if any(pattern_matches(p, name) for p in mandate.get("must_escalate", [])):
                v.reject(f"动作 {name} 命中授权书 must_escalate，必须改发 escalate")
                continue
            ok, cap, reason = _grant_for_action(mandate, name, target, params, msg["to"], self.participants)
            if ok:
                caps.append(cap)
            else:
                v.reject(reason)

        if not executors:
            v.reject(f"动作 {name} 没有可执行它的 Agent 授权书")

        scope = self.session.get("scope", {}) if msg["session"] is not None else {}
        scope_caps: list[str] = []
        matched = [s for s in scope.get("actions", []) if pattern_matches(s["action"], name)]
        if msg["session"] is None:
            # 会话外的动作只能起草，范围由授权书和会话外上限共同限制
            pass
        elif not matched:
            v.reject(f"动作 {name} 不在会话范围内")
        else:
            scope_env = scope.get("env")
            if scope_env and target.get("env") not in scope_env:
                v.reject(f"动作 {name} 的环境 {target.get('env', '未填')} 不在会话范围内")
            scope_accounts = scope.get("accounts")
            if scope_accounts and "account" in target and target["account"] not in scope_accounts:
                v.reject(f"动作 {name} 的账号 {target['account']} 不在会话范围内")
            scope_caps = [s["max_autonomy"] for s in matched]

        action_cap = min(caps, key=AUTONOMY_RANK.__getitem__) if caps else None
        scope_cap = max(scope_caps, key=AUTONOMY_RANK.__getitem__) if scope_caps else None
        return action_cap, scope_cap

    # ------------------------------------------------------------------
    # 有效自主度
    # ------------------------------------------------------------------
    def _effective_autonomy(
        self,
        msg: dict[str, Any],
        sender_mandate: dict[str, Any] | None,
        action_cap: str | None,
        scope_cap: str | None,
    ) -> tuple[str, str]:
        """返回（有效自主度，受限来源说明）。"""
        effective = "L3"
        source = "无额外限制"

        def apply(cap: str | None, label: str) -> None:
            nonlocal effective, source
            if cap is not None and AUTONOMY_RANK[cap] < AUTONOMY_RANK[effective]:
                effective, source = cap, label

        if "action" in msg:
            apply(action_cap, "授权书动作上限")
            apply(scope_cap, "会话范围动作上限")
        if msg["session"] is None:
            apply(SESSION_EXTERNAL_CAP, "会话外消息上限")
        apply(CLASS_CAP[msg["class"]], f"消息类别 {msg['class']} 的上限")
        trust_cap = self._trust_cap(msg)
        apply(trust_cap, "信任记录")
        return effective, source

    def _trust_cap(self, msg: dict[str, Any]) -> str | None:
        """信任记录的等级：对每个 Agent 接收方查表，取最低；未提供信任记录时不限制。"""
        if self.trust is None or msg["from"].startswith("principal:"):
            return None
        sender_principal = self._principal_of(msg["from"])
        levels: list[str] = []
        for recipient in msg["to"]:
            if recipient not in self.mandate_by_agent:
                continue
            peer_principal = self._principal_of(recipient)
            levels.append(_trust_level(self.trust, sender_principal, peer_principal, msg["class"]))
        if not levels:
            return None
        return min(levels, key=AUTONOMY_RANK.__getitem__)

    def _principal_of(self, agent: str) -> str:
        participant = self.participants.get(agent)
        if participant is not None:
            return participant["principal"]
        mandate = self.mandate_by_agent.get(agent)
        return mandate["principal"] if mandate is not None else agent


def _describe_schema_error(error: jsonschema.ValidationError) -> str:
    location = "/".join(str(p) for p in error.path) or "根对象"
    return f"{location}: {error.message}"


def is_pending_rollback(session: dict[str, Any], msg: dict[str, Any]) -> bool:
    """超时后仍允许的回滚：owner 对未完成的 cleanup 条目发出其 undo 动作（SPEC 第 6 节）。"""
    if msg.get("type") != "action_done":
        return False
    action = msg.get("action", {})
    cleanup_id = action.get("params", {}).get("cleanup_id")
    return any(
        item["id"] == cleanup_id
        and not item.get("done")
        and item["owner"] == msg["from"]
        and item["undo"] == action.get("name")
        for item in session.get("cleanup", [])
    )


def _mandate_within_limit(mandate: dict[str, Any]) -> bool:
    issued = parse_time(mandate["issued_at"])
    expires = parse_time(mandate["expires_at"])
    return expires - issued <= timedelta(days=MAX_MANDATE_DAYS)


def _mandate_valid_at(mandate: dict[str, Any], at: str) -> bool:
    moment = parse_time(at)
    return parse_time(mandate["issued_at"]) <= moment < parse_time(mandate["expires_at"])


def _grants_cover(mandate: dict[str, Any], name: str) -> bool:
    return any(pattern_matches(g["action"], name) for g in mandate.get("grants", []))


def _grant_for_action(
    mandate: dict[str, Any],
    name: str,
    target: dict[str, Any],
    params: dict[str, Any],
    recipients: list[str],
    participants: dict[str, dict[str, Any]],
) -> tuple[bool, str | None, str]:
    """检查执行方授权书。返回（是否通过，自主度上限，失败原因）。"""
    matching = [g for g in mandate.get("grants", []) if pattern_matches(g["action"], name)]
    if not matching:
        return False, None, f"动作 {name} 不在授权书 {mandate['id']} 的 grants 内"

    failures: list[str] = []
    passing_caps: list[str] = []
    for grant in matching:
        constraints = grant.get("constraints", {})
        reason = _constraint_failure(constraints, name, target, params, recipients, participants)
        if reason is None:
            passing_caps.append(grant["max_autonomy"])
        else:
            failures.append(reason)
    if not passing_caps:
        return False, None, failures[0]
    return True, max(passing_caps, key=AUTONOMY_RANK.__getitem__), ""


def _constraint_failure(
    constraints: dict[str, Any],
    name: str,
    target: dict[str, Any],
    params: dict[str, Any],
    recipients: list[str],
    participants: dict[str, dict[str, Any]],
) -> str | None:
    """检查单条 grant 的范围约束，返回失败原因或 None。"""
    allowed_envs = constraints.get("env")
    if allowed_envs is not None and target.get("env") not in allowed_envs:
        return f"动作 {name} 的环境 {target.get('env', '未填')} 不在授权范围内"

    allowed_accounts = constraints.get("accounts")
    if allowed_accounts is not None and "account" in target and target["account"] not in allowed_accounts:
        return f"动作 {name} 的账号 {target['account']} 越出授权账号范围"

    max_ttl = constraints.get("max_ttl_minutes")
    ttl = params.get("ttl_minutes")
    if max_ttl is not None and ttl is not None and ttl > max_ttl:
        return f"动作 {name} 的时限 {ttl} 分钟超过授权上限 {max_ttl} 分钟"

    peers = constraints.get("peers")
    if peers is not None:
        for recipient in recipients:
            participant = participants.get(recipient)
            if participant is not None and participant["principal"] not in peers:
                return f"动作 {name} 的对端 {participant['principal']} 不在授权的对端范围内"
    return None


def _trust_level(
    records: list[dict[str, Any]], principal: str, peer: str, msg_class: str
) -> str:
    for record in records:
        if (
            record.get("principal") == principal
            and record.get("peer") == peer
            and record.get("class") == msg_class
        ):
            return record["level"]
    return DEFAULT_TRUST_LEVEL


# ----------------------------------------------------------------------
# 加载工具
# ----------------------------------------------------------------------
def load_schemas(schema_dir: Path) -> dict[str, dict[str, Any]]:
    """加载四个 JSON Schema，返回以文件名（不含后缀）为键的字典。"""
    names = ["session", "mandate", "message", "agent-card"]
    result: dict[str, dict[str, Any]] = {}
    for name in names:
        path = schema_dir / f"{name}.schema.json"
        result[name] = json.loads(path.read_text(encoding="utf-8"))
    return result


def load_trust(data: Any) -> list[dict[str, Any]]:
    """信任记录可以是列表，也可以是 {"records": [...]}。"""
    if isinstance(data, dict):
        data = data.get("records", [])
    if not isinstance(data, list):
        raise ValueError("信任记录必须是数组或 {\"records\": [...]}")
    return data
