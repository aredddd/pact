"""测试公共夹具：加载 examples/qa-session 的会话、授权书、消息和信任记录。"""

import copy
import json
from pathlib import Path

import jsonschema
import pytest

from pact_validate.checker import Checker, load_schemas, load_trust

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "examples" / "qa-session"
SCHEMAS = load_schemas(REPO / "schemas")


def _load(name):
    return json.loads((EXAMPLE / name).read_text(encoding="utf-8"))


class Case:
    """一组可修改的输入，run() 返回每条消息的判定结果。"""

    def __init__(self):
        self.session = _load("session.json")
        self.mandates = {
            m["id"]: m
            for m in (_load("mandate-alice-backend.json"), _load("mandate-bob-qa.json"))
        }
        self.messages = _load("messages.json")
        self.trust = load_trust(_load("trust.json"))

    def run(self):
        checker = Checker(self.session, self.mandates, self.messages, self.trust)
        return checker.run(jsonschema.Draft202012Validator(SCHEMAS["message"]))

    def verdict(self, msg_id):
        return next(v for v in self.run() if v.message_id == msg_id)

    def message(self, msg_id):
        return next(m for m in self.messages if m["id"] == msg_id)


@pytest.fixture
def case():
    return Case()


@pytest.fixture
def clone():
    return copy.deepcopy
