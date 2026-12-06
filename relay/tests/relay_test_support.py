"""中继测试的公共支持：在后台线程起一个真实中继、假 webhook 接收端、示例数据读取。

不用 conftest.py：validator/tests 已经有一个 conftest，两个同名模块会在一次 pytest 运行里互相覆盖。
"""

from __future__ import annotations

import asyncio
import copy
import json
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from pact_relay import client
from pact_relay.core import RelayCore
from pact_relay.server import RelayServer
from pact_relay.store import Store, utc_now
from pact_relay.webhook import Notifier

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "examples" / "qa-session"

ALICE_AGENT = "bot:alice-backend"
ALICE = "feishu:ou_alice"
BOB_AGENT = "bot:bob-qa"
BOB = "feishu:ou_bob"


def example(name: str) -> Any:
    return json.loads((EXAMPLE / name).read_text(encoding="utf-8"))


def iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def now_iso(offset_seconds: float = 0) -> str:
    return iso(utc_now() + timedelta(seconds=offset_seconds))


def issue_all(db_path: Path) -> dict[str, str]:
    """示例两个 Agent 及其主人的令牌。"""
    return {
        "alice_bot": issue(db_path, ALICE, ALICE_AGENT),
        "bob_bot": issue(db_path, BOB, BOB_AGENT),
        "alice_owner": issue(db_path, ALICE),
        "bob_owner": issue(db_path, BOB),
    }


def set_trust(data_dir: Path, records: list[dict[str, Any]]) -> None:
    """主人确认后设置信任等级，经由命令行 admin trust-set。"""
    from pact_relay.cli import main

    for record in records:
        code = main(
            [
                "admin", "trust-set", "--data-dir", str(data_dir),
                "--principal", record["principal"], "--peer", record["peer"],
                "--class", record["class"], "--level", record["level"],
            ]
        )
        assert code == 0


def write_json(path: Path, data: Any) -> str:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(path)


def issue(db_path: Path, principal: str, agent: str | None = None) -> str:
    """直接写数据库签发令牌（等价于 admin issue-token）。"""
    store = Store(db_path)
    try:
        return store.issue_token(principal, agent, "test", utc_now())
    finally:
        store.close()


class RelayHarness:
    """在独立线程里运行的真实中继，监听 127.0.0.1 的随机端口。"""

    def __init__(
        self,
        data_dir: Path,
        *,
        ttl_interval: float = 0.1,
        webhooks: list[str] | None = None,
        feishu_webhooks: list[str] | None = None,
        feishu_secret: str | None = None,
    ) -> None:
        self.data_dir = data_dir
        self.db_path = data_dir / "relay.sqlite3"
        self.ttl_interval = ttl_interval
        self.notifier_args = (webhooks or [], feishu_webhooks or [], feishu_secret)
        self.url = ""
        self.store: Store | None = None
        self.server: RelayServer | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._error: BaseException | None = None

    def __enter__(self) -> RelayHarness:
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        if not self._ready.wait(10):
            raise RuntimeError("中继启动超时")
        if self._error is not None:
            raise self._error

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            # SQLite 连接必须在使用它的线程里创建
            self.store = Store(self.db_path)
            webhooks, feishu, secret = self.notifier_args
            notifier = Notifier(webhooks, feishu, secret, timeout=3)
            self.server = RelayServer(RelayCore(self.store), notifier, ttl_interval=self.ttl_interval)
            port = loop.run_until_complete(self.server.start("127.0.0.1", 0))
            self.url = f"ws://127.0.0.1:{port}"
        except BaseException as exc:  # noqa: BLE001
            self._error = exc
            self._ready.set()
            return
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            self.store.close()  # 与创建时同一线程关闭
            loop.close()

    def call(self, coro: Any) -> Any:
        """在中继的事件循环里执行一个协程（测试里用来触发 TTL 之外的内部操作）。"""
        assert self._loop is not None
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(10)

    def stop(self) -> None:
        if self._loop is None:
            return
        assert self.server is not None and self._thread is not None
        self.call(self.server.close())
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(10)

    # 测试辅助：直接查数据库
    def count(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        probe = Store(self.db_path)
        try:
            return int(probe.db.execute(sql, params).fetchone()[0])
        finally:
            probe.close()

    def session_state(self, session_id: str) -> str | None:
        probe = Store(self.db_path)
        try:
            session = probe.get_session(session_id)
            return session["state"] if session else None
        finally:
            probe.close()


class FakeWebhook:
    """本地假 webhook：记录每一次 POST 的 JSON 正文。"""

    def __init__(self) -> None:
        self.received: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        received = self.received
        lock = self._lock

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                with lock:
                    received.append({"path": self.path, "body": body})
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"code":0}')

            def log_message(self, *args: object) -> None:  # 测试时不输出访问日志
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}/hook"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def bodies(self) -> list[dict[str, Any]]:
        with self._lock:
            return [item["body"] for item in self.received]

    def wait_for(self, count: int, timeout: float = 5.0) -> list[dict[str, Any]]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if len(self.bodies()) >= count:
                break
            time.sleep(0.05)
        return self.bodies()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def qa_session(expires_at: str = "2030-01-01T00:00:00+08:00") -> dict[str, Any]:
    """示例会话的可登记版本：状态与签名由中继决定，清理项从未完成开始，过期时间可调。"""
    session = copy.deepcopy(example("session.json"))
    session.update(state="proposed", signatures=[], expires_at=expires_at)
    for item in session["cleanup"]:
        item["done"] = False
    return session


def qa_trust_records() -> list[dict[str, Any]]:
    return example("trust.json")["records"]


def load_example(name: str) -> Any:
    return example(name)


def start_qa_session(h: RelayHarness, tokens: dict[str, str], session: dict[str, Any] | None = None, sign: bool = True) -> str:
    """登记两份授权书、设置信任、登记会话，按需签齐。返回会话 ID。"""
    url = h.url
    session = session or qa_session()
    set_trust(h.data_dir, qa_trust_records())
    asyncio.run(client.register(url, tokens["alice_bot"], "mandate", load_example("mandate-alice-backend.json")))
    asyncio.run(client.register(url, tokens["bob_bot"], "mandate", load_example("mandate-bob-qa.json")))
    asyncio.run(client.register(url, tokens["bob_bot"], "session", session))
    if sign:
        asyncio.run(client.sign_session(url, tokens["alice_owner"], session["id"]))
        asyncio.run(client.sign_session(url, tokens["bob_owner"], session["id"]))
    return session["id"]
