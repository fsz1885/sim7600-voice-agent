"""One Beijing Qwen Audio Live WebSocket per call. The caller owns PCM pacing."""

import asyncio
import base64
import json
import logging
import math
import os
import re
import uuid
from contextlib import suppress
from pathlib import Path

from websockets.asyncio import client
from websockets.exceptions import InvalidStatus

from .duplex_types import LiveError, LiveEvent

_FRONTEND = "qwen-audio-4.0-realtime-preview"
_VOICES = {
    "zhixia",
    "yunshu",
    "xiaoman",
    "wanfeng",
    "qingyou",
    "poxiao",
    "maiya",
    "wulong",
    "xuesong",
}
# The websocket library otherwise logs request headers and audio at DEBUG.
_WIRE_LOG = logging.Logger("qwen-live-wire")
_WIRE_LOG.disabled = True


class QwenLive:
    input_rate = 16000
    output_rate = 24000

    def __init__(self, workspace: str, key: str, voice: str):
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", workspace):
            raise LiveError("请设置有效的北京地域 DASHSCOPE_WORKSPACE 业务空间 ID")
        if not re.fullmatch(r"[a-zA-Z0-9._~+/-]{1,4096}={0,2}", key):
            raise LiveError("请检查 DASHSCOPE_API_KEY 或 QWEN_LIVE_API_KEY_FILE")
        if voice not in _VOICES:
            raise LiveError("QWEN_LIVE_VOICE 音色不支持")
        self._url = (
            f"wss://{workspace}.cn-beijing.maas.aliyuncs.com"
            "/api-ws/v1/live?model=qwen-audio-3.1-live"
        )
        self._key = key
        self._voice = voice
        self._ws = None
        self._active = False
        self._greeted = False
        self._delegations: set[str] = set()
        self.usage_seconds = 0.0

    @classmethod
    def from_env(cls):
        key = os.getenv("DASHSCOPE_API_KEY", "").strip()
        path = os.getenv("QWEN_LIVE_API_KEY_FILE")
        if not key and path:
            try:
                source = Path(path)
                if not source.is_file() or source.stat().st_size > 8192:
                    raise ValueError
                key = source.read_text(encoding="utf-8-sig").strip()
            except (OSError, ValueError):
                raise LiveError("无法读取 QWEN_LIVE_API_KEY_FILE") from None
        return cls(
            os.getenv("DASHSCOPE_WORKSPACE", "").strip(),
            key,
            os.getenv("QWEN_LIVE_VOICE", "zhixia").strip(),
        )

    async def connect(self, instructions: str) -> None:
        if self._ws is not None:
            raise LiveError("千问 Live 会话已连接")
        self._greeted = False
        self._delegations.clear()
        self.usage_seconds = 0.0
        try:
            async with asyncio.timeout(15):
                # Explicit port prevents websockets 16 from following cross-origin redirects.
                self._ws = await client.connect(
                    self._url,
                    additional_headers={"Authorization": f"Bearer {self._key}"},
                    port=443,
                    proxy=None,
                    logger=_WIRE_LOG,
                    close_timeout=1,
                    compression=None,
                )
                await self._send(
                    "session.update",
                    session={
                        "model": _FRONTEND,
                        "voice": self._voice,
                        "instructions": instructions,
                        "modalities": ["text", "audio"],
                        "turn_detection": {"type": "duplex"},
                        "input_audio_format": "pcm",
                        "output_audio_format": "pcm",
                        "delegation": {"type": "client"},
                    },
                )
                event = await self._read()
                while event["type"] in ("session.created", "session.usage.updated"):
                    event = await self._read()
                session = event.get("session", {})
                # Some acknowledgements omit turn_detection. Reject explicit fallbacks.
                if (
                    event["type"] != "session.updated"
                    or session.get("model") != _FRONTEND
                    or session.get("turn_detection", {}).get("type", "duplex") != "duplex"
                    or session.get("delegation", {}).get("type", "client") != "client"
                ):
                    raise LiveError("千问 Live 未确认双工会话配置")
                self._active = True
        except LiveError:
            raise
        except InvalidStatus as exc:
            status = exc.response.status_code
            if status in (401, 403):
                raise LiveError("千问 Live 鉴权失败，请检查北京业务空间和密钥权限") from None
            if status == 429:
                raise LiveError("千问 Live 已限流，请检查并发或配额") from None
            raise LiveError("千问 Live 拒绝了连接请求") from None
        except Exception:
            raise LiveError("千问 Live 连接失败，请检查网络、北京业务空间及密钥权限") from None
        finally:
            if not self._active:
                await self.close()

    async def _send(self, kind: str, **fields) -> None:
        event = {"type": kind, "event_id": uuid.uuid4().hex, **fields}
        try:
            await self._ws.send(json.dumps(event, ensure_ascii=False))
        except Exception:
            raise LiveError("千问 Live 发送失败") from None

    async def _read(self) -> dict:
        try:
            event = json.loads(await self._ws.recv())
            if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                raise ValueError
        except (ValueError, TypeError, RecursionError):
            raise LiveError("千问 Live 返回了无效事件") from None
        except Exception:
            raise LiveError("千问 Live 连接异常断开") from None
        kind = event["type"]
        if kind == "error":
            # Server errors may quote request data. Never relay their raw contents.
            raise LiveError("千问 Live 服务返回错误，请检查权限、配额及会话配置")
        if kind == "session.closed":
            self._active = False
        if kind == "session.usage.updated" or (kind == "session.closed" and "usage" in event):
            try:
                seconds = event["usage"]["seconds"]
                if type(seconds) not in (int, float) or seconds < 0 or not math.isfinite(seconds):
                    raise ValueError
                self.usage_seconds = float(seconds)
            except (KeyError, ValueError, TypeError, OverflowError):
                raise LiveError("千问 Live 计费时长无效") from None
        return event

    async def greet(self) -> None:
        if not self._active:
            raise LiveError("千问 Live 会话未就绪")
        if self._greeted:
            return
        self._greeted = True
        # A commentary without delegation_id is foreground text. Don't create
        # a separate Responses backend task for the greeting in client mode.
        await self._send(
            "session.commentary.append",
            content="电话已接通。请按任务要求以 AI 助手身份开场。",
        )

    async def send_audio(self, pcm: bytes) -> None:
        if not self._active:
            raise LiveError("千问 Live 会话未就绪")
        if not isinstance(pcm, bytes) or not pcm or len(pcm) % 2:
            raise LiveError("千问 Live 需要完整的 PCM16 音频样本")
        await self._send("session.input_audio.append", audio=base64.b64encode(pcm).decode("ascii"))

    async def receive(self) -> LiveEvent:
        while self._active:
            event = await self._read()
            kind = event["type"]
            delta = event.get("delta")
            if kind == "session.output_audio.delta":
                try:
                    pcm = base64.b64decode(delta, validate=True)
                    if not pcm or len(pcm) % 2:
                        raise ValueError
                except (TypeError, ValueError):
                    raise LiveError("千问 Live 回复音频格式无效") from None
                return LiveEvent("audio", pcm)
            if kind in ("session.input_transcript.delta", "session.output_transcript.delta"):
                if not isinstance(delta, str):
                    raise LiveError("千问 Live 字幕格式无效")
                return LiveEvent(
                    "user" if kind == "session.input_transcript.delta" else "assistant", delta
                )
            if kind == "session.output_audio.interrupted":
                return LiveEvent("interrupt")
            if kind == "session.usage.updated":
                return LiveEvent("usage", self.usage_seconds)
            if kind == "session.delegation.created":
                task = event.get("delegation_id")
                if not isinstance(task, str) or not task:
                    raise LiveError("千问 Live 委派事件格式无效")
                if task not in self._delegations:
                    self._delegations.add(task)
                    await self._send(
                        "session.commentary.append",
                        delegation_id=task,
                        content="无法执行外部任务，请继续通过本次通话询问并确认信息。",
                    )
        return LiveEvent("closed")

    async def close(self) -> None:
        """Stop the receive loop first, then wait briefly for final billing data."""
        ws = self._ws
        if ws is None:
            return
        try:
            if self._active:
                with suppress(LiveError, TimeoutError):
                    async with asyncio.timeout(2):
                        await self._send("session.close")
                        while self._active:
                            await self._read()
        finally:
            self._active = False
            self._ws = None
            with suppress(Exception):
                await ws.close()
