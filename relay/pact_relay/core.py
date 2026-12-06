"""中继核心逻辑：令牌身份、注册、消息校验与路由、会话状态机、TTL。

这里不碰网络。网络层（server.py）只负责收发帧，把每个请求交给 RelayCore，
再把 RelayCore 产生的待推送投递和通知发出去。

消息校验直接复用 pact_validate.Checker，不另写一套规则。中继额外做的
检查只有四类：身份是否与令牌一致、收件人是否属于会话、会话状态（暂停、
closing、已关闭）、以及撤回和纠正的归属。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from pact_validate.checker import ACTION_TYPES, Checker, is_pending_rollback, load_schemas, parse_time
from pact_validate.cli import DEFAULT_SCHEMA_DIR

from . import trust as trust_rules
from .store import Store, iso, utc_now

PRINCIPAL_PREFIX = "principal:"
DEFAULT_REVOKE_WINDOW_MINUTES = 10


class RelayError(Exception):
    """请求级错误（注册失败等），返回给客户端，不产生消息记录。"""


@dataclass(frozen=True)
class Identity:
    """令牌绑定的身份。agent 为空表示纯主人令牌，只能发 decide、签会话、查看自己的信任记录。"""

    principal: str
    agent: str | None

    @property
    def key(self) -> str:
        """投递队列和连接使用的键：Agent ID，或 principal:<主人ID>。"""
        return self.agent if self.agent is not None else PRINCIPAL_PREFIX + self.principal


class RelayCore:
    def __init__(
        self,
        store: Store,
        schema_dir: Path = DEFAULT_SCHEMA_DIR,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.store = store
        self.clock = clock
        schemas = load_schemas(Path(schema_dir))
        self._schemas = schemas
        self._message_validator = Draft202012Validator(schemas["message"])
        self.pushes: list[tuple[str, sqlite3.Row]] = []      # 待推送给在线连接的投递
        self.notifications: list[dict[str, Any]] = []        # 待发出的 webhook 事件

    # ------------------------------------------------------------------
    # 身份
    # ------------------------------------------------------------------
    def authenticate(self, token: str | None) -> Identity | None:
        if not token:
            return None
        row = self.store.lookup_token(token)
        if row is None:
            return None
        return Identity(principal=row["principal"], agent=row["agent"])

    # ------------------------------------------------------------------
    # 注册
    # ------------------------------------------------------------------
    def register_card(self, ident: Identity, card: dict[str, Any]) -> dict[str, Any]:
        self._require_schema("agent-card", card, "名片")
        if ident.agent is None or card["agent"] != ident.agent or card["principal"] != ident.principal:
            raise RelayError("名片的 agent 与 principal 必须与令牌一致")
        self.store.put_card(card["agent"], card, self.clock())
        return {"agent": card["agent"]}

    def register_mandate(self, ident: Identity, mandate: dict[str, Any]) -> dict[str, Any]:
        self._require_schema("mandate", mandate, "授权书")
        if ident.agent is None or mandate["agent"] != ident.agent or mandate["principal"] != ident.principal:
            raise RelayError("授权书的 agent 与 principal 必须与令牌一致")
        if not mandate["signed_by"]:
            raise RelayError("授权书未签名")
        if self.store.get_mandate(mandate["id"]) is not None:
            raise RelayError(f"授权书 {mandate['id']} 已存在；授权书只追加，不覆盖")
        self.store.put_mandate(mandate, self.clock())
        return {"id": mandate["id"]}

    def register_session(self, ident: Identity, session: dict[str, Any]) -> dict[str, Any]:
        candidate = dict(session, state="proposed", signatures=[])
        candidate["cleanup"] = [dict(item, done=False) for item in session.get("cleanup", [])]
        self._require_schema("session", candidate, "会话")
        if self.store.get_session(candidate["id"]) is not None:
            raise RelayError(f"会话 {candidate['id']} 已存在")
        if candidate["created_by"] != ident.key:
            raise RelayError("created_by 必须与令牌一致")
        for participant in candidate["participants"]:
            mandate = self.store.get_mandate(participant["mandate"])
            if mandate is None:
                raise RelayError(f"缺少授权书 {participant['mandate']}，请先登记")
            if mandate["agent"] != participant["agent"] or mandate["principal"] != participant["principal"]:
                raise RelayError(f"授权书 {participant['mandate']} 与参与者 {participant['agent']} 不一致")
        if not _is_aware(candidate["created_at"]) or ("expires_at" in candidate and not _is_aware(candidate["expires_at"])):
            raise RelayError("会话的 created_at 和 expires_at 必须带时区")
        if "expires_at" not in candidate:
            start = parse_time(candidate["created_at"])
            candidate["expires_at"] = iso(start + timedelta(minutes=candidate["scope"]["ttl_minutes"]))
        self.store.put_session(candidate, candidate["created_at"])
        return {"id": candidate["id"], "state": candidate["state"], "expires_at": candidate["expires_at"]}

    def sign_session(self, ident: Identity, session_id: str) -> dict[str, Any]:
        session = self._session_or_error(session_id)
        if session["state"] != "proposed":
            raise RelayError(f"会话状态为 {session['state']}，只能签署 proposed 状态的会话")
        participant_principals = {p["principal"] for p in session["participants"]}
        if ident.principal not in participant_principals:
            raise RelayError("该主人不是本会话参与者")
        signed = {s["principal"] for s in session["signatures"]}
        if ident.principal in signed:
            raise RelayError("该主人已签署")
        now = self.clock()
        session["signatures"].append({"principal": ident.principal, "at": iso(now), "proof": "relay-token"})
        if {s["principal"] for s in session["signatures"]} >= participant_principals:
            session["state"] = "running"
        self.store.put_session(session, session["created_at"])
        return {"id": session_id, "state": session["state"], "signed": sorted(signed | {ident.principal})}

    # ------------------------------------------------------------------
    # 消息
    # ------------------------------------------------------------------
    def send(self, ident: Identity, msg: Any) -> dict[str, Any]:
        """校验一条消息。通过则落库、入投递队列；拒收也落库，但不转发。返回判定结果。"""
        now = self.clock()
        if not isinstance(msg, dict):
            return self._finish_rejected({}, ["消息不是 JSON 对象"], now)

        identity_reasons = []
        if msg.get("from") != ident.key:
            identity_reasons.append(f"身份冒充：from 为 {msg.get('from')}，令牌绑定的是 {ident.key}")
        if msg.get("on_behalf_of") != ident.principal:
            identity_reasons.append(f"on_behalf_of 与令牌绑定的主人 {ident.principal} 不一致")
        if identity_reasons:
            return self._finish_rejected(msg, identity_reasons, now)

        schema_errors = sorted(self._message_validator.iter_errors(msg), key=lambda e: list(e.path))
        if schema_errors:
            first = schema_errors[0]
            location = "/".join(str(p) for p in first.path) or "根对象"
            return self._finish_rejected(msg, [f"格式不合规：{location}: {first.message}"], now)
        if not _is_aware(msg["created_at"]):
            return self._finish_rejected(msg, ["created_at 必须带时区"], now)

        message_id = msg["id"]
        if self.store.accepted_message(message_id) is not None:
            return self._finish_rejected(msg, ["消息 id 已存在"], now)

        session_id = msg.get("session")
        session = self._session_for_message(msg, now)
        if session is None:
            return self._finish_rejected(msg, [f"会话 {session_id} 不存在"], now)

        relay_reasons = self._relay_reasons(msg, session, now)
        checker = Checker(
            session,
            self._mandates_for(session, msg),
            self._history(session_id) + [msg],
            self.store.trust_records(),
        )
        verdict = checker.run(self._message_validator)[-1]
        reasons = relay_reasons + verdict.reasons
        if reasons:
            return self._finish_rejected(msg, reasons, now, warnings=verdict.warnings, effective=verdict.effective)

        self.store.add_message(msg, "accepted", [], verdict.effective, now)
        self._apply(msg, ident, now)
        for recipient in msg["to"]:
            row = self.store.enqueue(recipient, "message", {"message": msg, "effective": verdict.effective}, now)
            self.pushes.append((recipient, row))
        return {
            "accepted": True,
            "message_id": message_id,
            "type": msg["type"],
            "reasons": [],
            "warnings": verdict.warnings,
            "effective": verdict.effective,
        }

    def get_message(self, ident: Identity, message_id: str) -> dict[str, Any] | None:
        """读取一条已通过的消息。只有发送方、收件方或发送方主人可以读取。"""
        msg = self.store.accepted_message(message_id)
        if msg is None:
            return None
        allowed = {msg["from"], *msg["to"]}
        if ident.key in allowed or ident.principal == msg.get("on_behalf_of"):
            return msg
        return None

    def ack(self, ident: Identity, seq: int) -> bool:
        return self.store.ack(ident.key, seq)

    def pending_for(self, key: str) -> list[sqlite3.Row]:
        return self.store.undelivered(key)

    def trust_view(self, ident: Identity) -> list[dict[str, Any]]:
        result = []
        for record in self.store.trust_records(ident.principal):
            suggestion = trust_rules.suggestion(record)
            result.append(dict(record, suggestion=suggestion))
        return result

    def drain(self) -> tuple[list[tuple[str, sqlite3.Row]], list[dict[str, Any]]]:
        """取出并清空待推送的投递和待发出的通知，由网络层处理。"""
        pushes, notifications = self.pushes, self.notifications
        self.pushes, self.notifications = [], []
        return pushes, notifications

    # ------------------------------------------------------------------
    # TTL
    # ------------------------------------------------------------------
    def tick(self) -> None:
        """会话超时自动进入 closing（或未签齐时 cancelled），并通知未完成清理的 owner。"""
        now = self.clock()
        for session in self.store.sessions_in_states(("proposed", "running", "paused")):
            expires = session.get("expires_at")
            if not expires or parse_time(expires) > now:
                continue
            if session["state"] == "proposed":
                session["state"] = "cancelled"
                self.store.put_session(session, session["created_at"])
                continue
            session["state"] = "closing"
            self.store.put_session(session, session["created_at"])
            pending = [item for item in session["cleanup"] if not item.get("done")]
            self.notifications.append(
                {"event": "ttl_expired", "session": session["id"], "pending_cleanup": pending}
            )
            owners = sorted({item["owner"] for item in pending})
            for owner in owners:
                owned = [item for item in pending if item["owner"] == owner]
                row = self.store.enqueue(
                    owner,
                    "notice",
                    {"event": "ttl_expired", "session": session["id"], "pending_cleanup": owned},
                    now,
                )
                self.pushes.append((owner, row))

    # ------------------------------------------------------------------
    # 内部实现
    # ------------------------------------------------------------------
    def _require_schema(self, name: str, data: dict[str, Any], label: str) -> None:
        errors = sorted(Draft202012Validator(self._schemas[name]).iter_errors(data), key=lambda e: list(e.path))
        if errors:
            first = errors[0]
            location = "/".join(str(p) for p in first.path) or "根对象"
            raise RelayError(f"{label}格式不合规：{location}: {first.message}")

    def _session_or_error(self, session_id: str) -> dict[str, Any]:
        session = self.store.get_session(session_id)
        if session is None:
            raise RelayError(f"会话 {session_id} 不存在")
        return session

    def _session_for_message(self, msg: dict[str, Any], now: datetime) -> dict[str, Any] | None:
        session_id = msg.get("session")
        if session_id is None:
            # 会话外消息没有会话，校验器用一个空会话即可（会话外上限 L1 由校验器处理）
            return {
                "pact": "0",
                "id": None,
                "title": "会话外消息",
                "participants": [],
                "contracts": [],
                "scope": {"env": [], "actions": [], "ttl_minutes": 1},
                "signatures": [],
                "cleanup": [],
                "state": "running",
                "created_by": "",
                "created_at": iso(now),
            }
        if not isinstance(session_id, str):
            return None
        return self.store.get_session(session_id)

    def _history(self, session_id: str | None) -> list[dict[str, Any]]:
        if session_id is None:
            return []
        return self.store.accepted_messages(session_id)

    def _mandates_for(self, session: dict[str, Any], msg: dict[str, Any]) -> dict[str, dict[str, Any]]:
        mandates: dict[str, dict[str, Any]] = {}
        if session.get("id") is not None:
            for participant in session["participants"]:
                mandate = self.store.get_mandate(participant["mandate"])
                if mandate is not None:
                    mandates[mandate["id"]] = mandate
            return mandates
        # 会话外消息：只需要发送方和收件方的授权书
        by_agent = self.store.mandates_by_agent()
        for agent in {msg.get("from"), *msg.get("to", [])}:
            if agent in by_agent:
                mandates[by_agent[agent]["id"]] = by_agent[agent]
        return mandates

    def _relay_reasons(self, msg: dict[str, Any], session: dict[str, Any], now: datetime) -> list[str]:
        """中继层的额外检查。会话外消息只需要通过校验器即可。"""
        if session.get("id") is None:
            return []
        reasons: list[str] = []
        state = session["state"]
        msg_type = msg.get("type")

        if state == "closed":
            reasons.append("会话已关闭，不接受消息")

        participants = session["participants"]
        allowed_recipients = {p["agent"] for p in participants} | {
            PRINCIPAL_PREFIX + p["principal"] for p in participants
        }
        for recipient in msg.get("to", []):
            if recipient not in allowed_recipients:
                reasons.append(f"收件人 {recipient} 不是本会话参与者")

        if state == "closing" and "action" in msg and not is_pending_rollback(session, msg):
            reasons.append("会话已进入 closing，只接受回滚动作与非动作消息")

        open_escalations = self.store.open_escalations(session["id"])
        if state == "paused" and msg_type in ACTION_TYPES:
            paused_refs = {row["ref"] for row in open_escalations}
            if msg.get("ref") in paused_refs:
                reasons.append(f"升级待决，涉及条目 {msg.get('ref')} 的动作必须暂停")

        if msg_type == "decide":
            escalation = self.store.find_open_escalation(msg.get("in_reply_to", "") or "")
            if escalation is None or escalation["session"] != session["id"]:
                reasons.append("decide 必须回复本会话一个待决的 escalate")

        if msg_type == "revoke" or msg.get("supersedes"):
            target_id = msg.get("in_reply_to") if msg_type == "revoke" else msg.get("supersedes")
            original = self.store.accepted_message(target_id or "")
            if original is None:
                reasons.append(f"指向的消息 {target_id} 不存在或未通过")
            elif original["from"] != msg.get("from"):
                reasons.append("只能撤回或纠正自己发出的消息")
            elif msg_type == "revoke":
                window = self._revoke_window_minutes(msg.get("from", ""))
                elapsed = parse_time(msg["created_at"]) - parse_time(original["created_at"])
                if elapsed > timedelta(minutes=window):
                    reasons.append(f"超出撤回窗口 {window} 分钟")
        return reasons

    def _revoke_window_minutes(self, agent: str) -> int:
        mandates = self.store.mandates_by_agent()
        mandate = mandates.get(agent)
        if mandate is None:
            return DEFAULT_REVOKE_WINDOW_MINUTES
        policy = mandate.get("trust_policy", {})
        return int(policy.get("revoke_window_minutes", DEFAULT_REVOKE_WINDOW_MINUTES))

    def _apply(self, msg: dict[str, Any], ident: Identity, now: datetime) -> None:
        """通过校验的消息产生的状态变化：会话状态、升级、清理登记、信任计数、通知。"""
        msg_type = msg["type"]
        session_id = msg.get("session")

        if session_id is not None:
            session = self.store.get_session(session_id)
            assert session is not None
            if msg_type == "escalate":
                if session["state"] == "running":
                    session["state"] = "paused"
                self.store.add_escalation(msg["id"], session_id, msg["ref"])
                self.notifications.append({"event": "escalate", "session": session_id, "message": msg})
            elif msg_type == "decide":
                self.store.set_escalation_status(msg["in_reply_to"], "decided")
                if not self.store.open_escalations(session_id) and session["state"] == "paused":
                    session["state"] = "running"
            elif msg_type == "close":
                session["state"] = "closed"
            elif msg_type == "action_done":
                self._mark_rollback_done(session, msg)
            self.store.put_session(session, session["created_at"])

        if msg_type == "revoke":
            self._correct(self.store.accepted_message(msg["in_reply_to"]), "revoked")
        if msg.get("supersedes"):
            self._correct(self.store.accepted_message(msg["supersedes"]), "edited")

        self._count_sent(msg, ident)

    def _mark_rollback_done(self, session: dict[str, Any], msg: dict[str, Any]) -> None:
        if not is_pending_rollback(session, msg):
            return
        cleanup_id = msg["action"]["params"]["cleanup_id"]
        for item in session["cleanup"]:
            if item["id"] == cleanup_id:
                item["done"] = True
        if session["state"] == "closing" and all(item.get("done") for item in session["cleanup"]):
            session["state"] = "closed"

    def _peer_principals(self, msg: dict[str, Any]) -> list[str]:
        peers = []
        for recipient in msg.get("to", []):
            if recipient.startswith(PRINCIPAL_PREFIX):
                continue
            principal = self.store.principal_of_agent(recipient)
            if principal is not None:
                peers.append(principal)
        return sorted(set(peers))

    def _count_sent(self, msg: dict[str, Any], ident: Identity) -> None:
        if ident.agent is None:
            return
        for peer in self._peer_principals(msg):
            record = self.store.get_trust(ident.principal, peer, msg["class"])
            if record is None:
                record = trust_rules.new_record(ident.principal, peer, msg["class"])
            self.store.put_trust(trust_rules.record_sent(record))

    def _correct(self, original: dict[str, Any] | None, kind: str) -> None:
        if original is None:
            return
        principal = original["on_behalf_of"]
        for peer in self._peer_principals(original):
            record = self.store.get_trust(principal, peer, original["class"])
            if record is None:
                record = trust_rules.new_record(principal, peer, original["class"])
            self.store.put_trust(trust_rules.record_correction(record, kind))

    def _finish_rejected(
        self,
        msg: Any,
        reasons: list[str],
        now: datetime,
        warnings: list[str] | None = None,
        effective: str | None = None,
    ) -> dict[str, Any]:
        record = msg if isinstance(msg, dict) else {}
        self.store.add_message(record, "rejected", reasons, effective, now)
        return {
            "accepted": False,
            "message_id": record.get("id"),
            "type": record.get("type"),
            "reasons": reasons,
            "warnings": warnings or [],
            "effective": effective,
        }


def _is_aware(text: str) -> bool:
    try:
        return parse_time(text).tzinfo is not None
    except ValueError:
        return False
