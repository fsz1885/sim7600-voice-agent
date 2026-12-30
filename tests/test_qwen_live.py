"""No account or modem needed. All calls use a loopback WebSocket."""

import asyncio
import base64
import json
import logging
from contextlib import asynccontextmanager

import pytest

pytest.importorskip("websockets", minversion="16.0")
client = pytest.importorskip("websockets.asyncio.client")
server = pytest.importorskip("websockets.asyncio.server")

from voice_agent.platform.duplex_types import LiveError, LiveEvent  # noqa: E402
from voice_agent.platform.qwen_live import QwenLive  # noqa: E402

SECRET = "sk-test-this-must-not-be-logged"
MODEL = "qwen-audio-4.0-realtime-preview"


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", SECRET)
    monkeypatch.setenv("DASHSCOPE_WORKSPACE", "ws-offline")
    monkeypatch.delenv("QWEN_LIVE_VOICE", raising=False)
    monkeypatch.delenv("QWEN_LIVE_API_KEY_FILE", raising=False)


def test_credentials(configured, monkeypatch, tmp_path):
    path = tmp_path / "key"
    monkeypatch.setenv("QWEN_LIVE_API_KEY_FILE", str(path))
    assert SECRET not in repr(QwenLive.from_env())  # Nonempty environment key takes priority.
    monkeypatch.delenv("DASHSCOPE_API_KEY")
    with pytest.raises(LiveError):
        QwenLive.from_env()
    path.write_text(f"\ufeff{SECRET}\n", encoding="utf-8")
    assert QwenLive.from_env()._key == SECRET


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("DASHSCOPE_WORKSPACE", ""),
        ("DASHSCOPE_WORKSPACE", "attacker.invalid/"),
        ("DASHSCOPE_WORKSPACE", "-bad"),
        ("DASHSCOPE_API_KEY", ""),
        ("DASHSCOPE_API_KEY", SECRET + "\r\nX-Other: secret"),
        ("QWEN_LIVE_VOICE", "not-a-voice"),
    ],
)
def test_invalid_configuration(configured, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(LiveError) as exc:
        QwenLive.from_env()
    assert SECRET not in str(exc.value)


@asynccontextmanager
async def loopback(monkeypatch, handler):
    real_connect = client.connect
    logger = logging.Logger("silent-test-server")
    logger.disabled = True
    async with server.serve(handler, "127.0.0.1", 0, logger=logger) as local:
        port = local.sockets[0].getsockname()[1]

        def redirect(url, **kwargs):
            assert url == (
                "wss://ws-offline.cn-beijing.maas.aliyuncs.com"
                "/api-ws/v1/live?model=qwen-audio-3.1-live"
            )
            assert kwargs.pop("port") == 443
            assert kwargs["proxy"] is None
            return real_connect(f"ws://127.0.0.1:{port}", **kwargs)

        monkeypatch.setattr(client, "connect", redirect)
        async with asyncio.timeout(5):
            yield QwenLive.from_env()


async def send(ws, kind, **fields):
    await ws.send(json.dumps({"type": kind, **fields}))


def test_duplex_roundtrip(configured, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    sent = []
    pcm = bytes(range(64)) * 10

    async def peer(ws):
        assert ws.request.headers["Authorization"] == "Bearer " + SECRET
        await send(ws, "session.created", session={"id": "session1"})
        sent.append(json.loads(await ws.recv()))
        await send(ws, "session.updated", session={"model": MODEL})
        for _ in range(2):
            sent.append(json.loads(await ws.recv()))
        await send(ws, "session.input_transcript.delta", delta="你好")
        await send(ws, "session.output_transcript.delta", delta="请问")
        await send(ws, "session.output_audio.delta", delta=base64.b64encode(pcm).decode())
        await send(ws, "session.output_audio.interrupted")
        for _ in range(2):
            await send(ws, "session.delegation.created", event_id="e", delegation_id="t")
        await send(ws, "session.commentary.appended")
        await send(ws, "session.usage.updated", usage={"seconds": 5})
        for _ in range(2):
            sent.append(json.loads(await ws.recv()))
        await send(ws, "session.usage.updated", usage={"seconds": 10})
        await send(ws, "session.closed", usage={"seconds": 10.25}, reason="close_requested")

    async def run():
        async with loopback(monkeypatch, peer) as live:
            await live.connect("请代问开放时间")
            await live.greet()
            await live.greet()
            await live.send_audio(pcm)
            assert await live.receive() == LiveEvent("user", "你好")
            assert await live.receive() == LiveEvent("assistant", "请问")
            assert await live.receive() == LiveEvent("audio", pcm)
            assert await live.receive() == LiveEvent("interrupt")
            assert await live.receive() == LiveEvent("usage", 5.0)
            await live.close()
            await live.close()
            assert live.usage_seconds == 10.25

    asyncio.run(run())
    assert SECRET not in caplog.text
    assert [event["type"] for event in sent] == [
        "session.update",
        "session.commentary.append",
        "session.input_audio.append",
        "session.commentary.append",
        "session.close",
    ]
    assert len({item["event_id"] for item in sent}) == len(sent)
    assert sent[0]["session"] == {
        "model": MODEL,
        "voice": "zhixia",
        "modalities": ["text", "audio"],
        "instructions": "请代问开放时间",
        "turn_detection": {"type": "duplex"},
        "delegation": {"type": "client"},
        "input_audio_format": "pcm",
        "output_audio_format": "pcm",
    }
    assert "电话已接通" in sent[1]["content"] and "delegation_id" not in sent[1]
    assert base64.b64decode(sent[2]["audio"]) == pcm
    assert sent[3]["delegation_id"] == "t"


@pytest.mark.parametrize(
    "bad",
    [
        "not json",
        '{"type":"session.output_audio.delta","delta":"%%%"}',
        '{"type":"session.output_audio.delta","delta":"YQ=="}',
        '{"type":"session.usage.updated","usage":{"seconds":-1}}',
        '{"type":"session.input_transcript.delta","delta":1}',
        json.dumps({"type": "error", "error": {"message": SECRET}}),
        None,
    ],
)
def test_rejects_invalid_response_or_disconnect(configured, monkeypatch, bad):
    async def peer(ws):
        await ws.recv()
        await send(ws, "session.updated", session={"model": MODEL})
        if bad is not None:
            await ws.send(bad)
        await ws.close(reason=SECRET)

    async def run():
        async with loopback(monkeypatch, peer) as live:
            await live.connect("test")
            with pytest.raises(LiveError) as exc:
                await live.receive()
            assert SECRET not in str(exc.value)
            await live.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "reply",
    [
        {"type": "error", "error": {"code": "invalid_session_configuration", "message": SECRET}},
        {"type": "session.updated", "session": {"model": "wrong-model"}},
        {"type": "session.updated", "session": {"model": MODEL, "turn_detection": {"type": "vad"}}},
        {
            "type": "session.updated",
            "session": {"model": MODEL, "delegation": {"type": "responses"}},
        },
    ],
)
def test_handshake_refusal_does_not_echo_provider_data(configured, monkeypatch, reply):
    async def peer(ws):
        await ws.recv()
        await ws.send(json.dumps(reply))
        await ws.wait_closed()

    async def run():
        async with loopback(monkeypatch, peer) as live:
            with pytest.raises(LiveError) as exc:
                await live.connect("test")
            assert SECRET not in str(exc.value)
            assert live._ws is None

    asyncio.run(run())


def test_remote_end(configured, monkeypatch):
    async def peer(ws):
        await ws.recv()
        await send(ws, "session.updated", session={"model": MODEL})
        await send(ws, "session.closed", usage={"seconds": 9}, reason="remote_hangup")

    async def run():
        async with loopback(monkeypatch, peer) as live:
            await live.connect("test")
            with pytest.raises(LiveError):
                await live.send_audio(b"\x00")
            assert await live.receive() == LiveEvent("closed")
            assert live.usage_seconds == 9
            await live.close()

    asyncio.run(run())
