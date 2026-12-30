"""Exercise both workbench call paths, without opening a modem or a paid session."""

import asyncio
import base64
import json

import httpx
import pytest

from voice_agent.platform.duplex_types import LiveError, LiveEvent
from voice_agent.platform.engine import Engine
from voice_agent.platform.state import Action, Store
from voice_agent.platform.tools import Tools
from voice_agent.platform.voice_providers import PROVIDERS, ProviderSpec

pytest.importorskip("scipy")
pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from voice_agent.platform.api import create_app  # noqa: E402
from voice_agent.platform.phone import PhoneController, pcm_wav  # noqa: E402


class Session:
    input_rate, output_rate = 16000, 24000
    usage_seconds = 0.0

    def __init__(self):
        self.events = asyncio.Queue()
        self.calls = []
        self.inputs = []
        self.connected = asyncio.Event()
        self.greeting = asyncio.Event()
        self.refuse = False

    async def connect(self, instructions):
        self.calls.append("connect")
        self.instructions = instructions
        self.connected.set()
        if self.refuse:
            raise LiveError("授权失败")

    async def greet(self):
        self.calls.append("greet")
        self.greeting.set()

    async def send_audio(self, pcm):
        self.inputs.append(pcm)

    async def receive(self):
        return await self.events.get()

    async def close(self):
        self.usage_seconds = 3.5
        self.calls.append("close")

    def emit(self, kind, data=b""):
        self.events.put_nowait(LiveEvent(kind, data))


class Modem:
    def __init__(self):
        self.paths, self.writes = [], []
        self.active = True
        self.block = False
        self.generation = 0
        self.hangup_fails = False

    def handle(self, request):
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        self.paths.append(path)
        if path == "/status":
            result = {"calls": [{"status": 0}] if self.active else []}
        elif path == "/audio/start":
            result = {"generation": self.generation}
        elif path == "/audio/frames":
            if not self.active:
                return httpx.Response(409)
            seq = int(request.url.params["after"]) + 1
            result = {
                "frames": [{"sequence": seq, "pcm": base64.b64encode(bytes(320)).decode()}],
                "sent_bytes": sum(len(pcm) for _, pcm in self.writes),
                "received_bytes": seq * 320,
                "queued_frames": 0,
                "error": None,
            }
        elif path == "/audio/write":
            if self.block:
                return httpx.Response(429)
            assert body["generation"] == self.generation
            self.writes.append((body["generation"], base64.b64decode(body["pcm"])))
            result = {"accepted": True}
        elif path == "/audio/interrupt":
            self.generation += 1
            result = {"generation": self.generation}
        elif path == "/hangup" and self.hangup_fails:
            return httpx.Response(503)
        else:
            assert path in ("/dial", "/hangup")
            result = {"accepted": True}
        return httpx.Response(200, json=result)


async def until(check):
    async with asyncio.timeout(3):
        while not check():
            await asyncio.sleep(0.005)


@pytest.fixture
def rig(monkeypatch, tmp_path):
    session, modem = Session(), Modem()
    monkeypatch.setitem(PROVIDERS, "fake", ProviderSpec("Test", "offline", lambda: session))
    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(modem.handle), **kw),
    )
    key = tmp_path / "modem-key"
    key.write_text("offline")
    store = Store(tmp_path / "db")
    phone = PhoneController(store, None, Tools(tmp_path), None, tmp_path, "http://sim", key)
    yield phone, session, modem
    store.close()


def test_two_way_media_transcripts_stop_and_switch_to_legacy(rig):
    phone, session, modem = rig

    class Speech:
        def synthesize(self, text):
            return pcm_wav(bytes(320))

        def transcribe(self, audio):
            return "预热"

    async def run():
        task = phone.start("12345", "确认服务价格", voice_provider="fake")
        await until(session.greeting.is_set)
        assert session.calls == ["connect", "greet"]
        assert "确认服务价格" in session.instructions
        assert modem.paths[:3] == ["/dial", "/status", "/audio/start"]
        session.emit("audio", bytes(960))
        await until(lambda: len(modem.writes) and len(session.inputs) >= 3)
        assert modem.writes == [(0, bytes(320))]
        assert all(len(x) == 640 for x in session.inputs)
        session.emit("user", "请挂断")
        session.emit("assistant", "好的")
        session.emit("user", "电话")
        await asyncio.wait_for(phone.job, 2)
        assert session.calls[-1] == "close"
        assert modem.paths.count("/hangup") == 1
        assert phone.live["turns"] == 1 and phone.live["usage_seconds"] == 3.5
        assert phone.live["first_audio_ms"] is not None
        saved = phone.store.get(task["id"])
        assert saved["status"] == "completed"
        assert [m["content"] for m in saved["messages"]][-2:] == ["请挂断电话", "好的"]
        assert phone.store.events(task["id"])[-1]["payload"]["voice_provider"] == "fake"

        phone.speech = Speech()
        legacy = phone.start("12345", "original")
        await until(lambda: len(modem.writes) > 1)
        assert legacy["voice_provider"] == "legacy"
        assert phone.live["first_audio_ms"] is not None
        assert "usage_seconds" not in phone.live
        await phone.stop()
        assert modem.paths.count("/dial") == modem.paths.count("/hangup") == 2
        assert session.calls.count("connect") == 1

    asyncio.run(run())


@pytest.mark.parametrize("manual", [True, False])
def test_interrupt_during_backpressure_keeps_listening(rig, manual):
    phone, session, modem = rig

    async def run():
        modem.block = True
        phone.start("12345", "test", voice_provider="fake")
        session.emit("audio", b"\x00\x40" * 24000)
        await until(lambda: "/audio/write" in modem.paths)
        if manual:
            await phone.interrupt()
            session.emit("audio", b"\x00\x40" * 480)
        else:
            session.emit("interrupt")
        await until(lambda: modem.generation == 1)
        count = len(session.inputs)
        modem.block = False
        session.emit("user", "新问题")
        session.emit("audio", bytes(960))
        await until(lambda: len(modem.writes) and len(session.inputs) > count)
        assert modem.writes == [(1, bytes(320))]
        assert phone.live["interruptions"] == 1
        modem.active = False
        await asyncio.wait_for(phone.job, 2)
        assert phone.live["status"] == "ended"
        assert session.calls[-1] == "close"
        assert modem.paths[-1] == "/hangup"

    asyncio.run(run())


def test_refusal_prevents_dial_and_does_not_fall_back(rig):
    phone, session, modem = rig

    async def run():
        session.refuse = True
        phone.start("12345", "test", voice_provider="fake")
        await phone.job
        assert not modem.paths
        assert session.calls == ["connect", "close"]
        assert phone.live["status"] == "error"

    asyncio.run(run())


def test_early_disconnect_releases_modem_without_redial(rig):
    phone, session, modem = rig

    async def run():
        phone.start("12345", "test", voice_provider="fake")
        session.emit("closed")
        await asyncio.wait_for(phone.job, 2)
        assert phone.live["status"] == "error"
        assert modem.paths.count("/dial") == modem.paths.count("/hangup") == 1
        assert session.calls == ["connect", "greet", "close"]

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["phone.dial", "phone.answer"])
def test_approved_task_transfers_existing_session_without_redial(rig, operation):
    phone, session, modem = rig
    operations = []

    class Planner:
        async def decide(self, task, catalog):
            args = {"number": "12345"} if operation == "phone.dial" else {}
            return Action(action="call_tool", tool=operation, arguments=args)

    async def execute(name, *args):
        operations.append(name)
        assert session.connected.is_set()
        return {"accepted": True}

    async def run():
        phone.tools.execute = execute
        engine = Engine(phone.store, Planner(), phone.tools)
        engine.phone = phone
        task = phone.store.create("问价", [], voice_provider="fake")
        engine.start(task["id"])
        await engine.jobs[task["id"]]
        task = phone.store.get(task["id"])
        assert task["status"] == "waiting_approval"
        assert not operations and not session.calls
        task["pending"]["approved"] = True
        phone.store.save(task, "approved")
        engine.start(task["id"])
        await engine.jobs[task["id"]]
        await until(session.greeting.is_set)
        assert operations == [operation]
        assert "/dial" not in modem.paths and "/answer" not in modem.paths
        assert ("来电" in session.instructions) == (operation == "phone.answer")
        await phone.stop()
        assert session.calls == ["connect", "greet", "close"]
        assert modem.paths[-1] == "/hangup"
        assert phone.live["task_id"] == task["id"]

    asyncio.run(run())


def test_provider_discovery_and_handshake_never_dial_or_expose_secrets(tmp_path, monkeypatch):
    session = Session()
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-secret-private")
    monkeypatch.setenv("DASHSCOPE_WORKSPACE", "ws-demo")
    monkeypatch.setitem(PROVIDERS, "fake", ProviderSpec("Test", "offline", lambda: session))
    with TestClient(create_app(tmp_path)) as client:
        response = client.get("/api/phone/providers")
        assert "sk-secret-private" not in response.text
        assert not session.calls and response.json()["default"] == "legacy"
        test = "/api/phone/providers/fake/test"
        assert client.post(test).status_code == 403
        client.headers["X-Agent-UI"] = "1"
        assert client.post(test).json()["ok"]
        assert session.calls == ["connect", "close"]
        assert not client.get("/api/tasks").json()
        for path in ("/api/phone/start", "/api/tasks"):
            body = {"goal": "test", "voice_provider": "missing"}
            if path.endswith("start"):
                body["number"] = "12345"
            assert client.post(path, json=body).status_code == 422


def test_stop_immediately_after_handoff_still_releases_the_call(rig):
    phone, session, modem = rig
    operations = []

    async def execute(name, *args):
        operations.append(name)

    async def run():
        phone.tools.execute = execute
        task = phone.store.create("test", [], voice_provider="fake")
        phone.start("", "test", task_id=task["id"], attached=True, prepared=session)
        await phone.stop()
        assert operations == ["phone.hangup"] and not modem.paths
        assert phone.live["status"] == "stopped" and session.calls == ["close"]

    asyncio.run(run())


def test_failed_release_is_visible_even_if_stop_was_requested(rig):
    phone, session, modem = rig

    async def run():
        modem.hangup_fails = True
        task = phone.start("12345", "test", voice_provider="fake")
        await until(session.greeting.is_set)
        await phone.stop()
        saved = phone.store.get(task["id"])
        assert phone.live["status"] == "error" and saved["status"] == "failed"
        assert "释放未确认" in saved["result"]
        assert session.calls[-1] == "close"

    asyncio.run(run())


def test_lost_dial_response_closes_prepared_session_and_never_redials(rig):
    phone, session, modem = rig
    operations = []

    class Planner:
        async def decide(self, task, catalog):
            return Action(action="call_tool", tool="phone.dial", arguments={"number": "12345"})

    async def execute(name, *args):
        operations.append(name)
        if name == "phone.dial":
            raise TimeoutError

    async def run():
        phone.tools.execute = execute
        engine = Engine(phone.store, Planner(), phone.tools)
        engine.phone = phone
        task = phone.store.create("test", ["12345"], voice_provider="fake")
        engine.start(task["id"])
        await engine.jobs[task["id"]]
        assert operations == ["phone.dial", "phone.hangup"]
        assert session.calls == ["connect", "close"]
        assert not modem.paths
        with pytest.raises(ValueError, match="未知"):
            engine.start(task["id"])

    asyncio.run(run())


def test_failed_preflight_consumes_once_only_approval(rig):
    phone, session, modem = rig

    class Planner:
        async def decide(self, task, catalog):
            return Action(action="call_tool", tool="phone.answer", arguments={})

    async def run():
        engine = Engine(phone.store, Planner(), phone.tools)
        engine.phone = phone
        task_id = phone.store.create("请接听", [], voice_provider="fake")["id"]
        engine.start(task_id)
        await engine.jobs[task_id]
        task = phone.store.get(task_id)
        assert task["status"] == "waiting_approval"
        task["pending"]["approved"] = True
        phone.store.save(task, "approved")
        session.refuse = True
        engine.start(task_id)
        await engine.jobs[task_id]
        task = phone.store.get(task_id)
        assert task["status"] == "paused" and not task["pending"]
        assert not task["executions"]
        session.refuse = False
        engine.start(task_id)
        await engine.jobs[task_id]
        assert phone.store.get(task_id)["status"] == "waiting_approval"
        assert session.calls == ["connect", "close"] and not modem.paths

    asyncio.run(run())


def test_missing_credentials_disable_only_live(rig, monkeypatch):
    phone, _, modem = rig
    for name in ("DASHSCOPE_WORKSPACE", "DASHSCOPE_API_KEY", "QWEN_LIVE_API_KEY_FILE"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(LiveError):
        phone.start("12345", "test", voice_provider="qwen_live")
    assert not phone.store.list() and not modem.paths
