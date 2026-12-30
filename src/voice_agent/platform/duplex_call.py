"""Real-time, bidirectional telephone media, independent of the provider protocol."""

import asyncio
import base64
import time
from typing import TYPE_CHECKING

from .duplex_pcm import PCMResampler
from .duplex_types import DuplexProvider, LiveError

if TYPE_CHECKING:
    from .phone import PhoneController


class DuplexCall:
    def __init__(self, phone: "PhoneController", provider: DuplexProvider):
        self.phone = phone
        self.provider = provider
        self.uplink = PCMResampler(8000, provider.input_rate)
        self.downlink = PCMResampler(provider.output_rate, 8000)
        self.playback = bytearray()
        self.ready = asyncio.Event()
        self.manual_mute = False
        self.lock = asyncio.Lock()
        self.text: dict[str, str] = {}
        self.flush_timers: dict[str, asyncio.TimerHandle] = {}
        self.next_write = 0.0

    async def run(self, seconds: int):
        # A full modem queue must never block reading the server's interruption event.
        jobs = [
            asyncio.create_task(self._upload()),
            asyncio.create_task(self._receive()),
            asyncio.create_task(self._play()),
        ]
        try:
            done, _ = await asyncio.wait(jobs, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
            for job in done:
                job.result()
        finally:
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            for role in list(self.text):
                self._flush_text(role)

    async def _upload(self):
        sequence = 0
        next_frame = time.monotonic()
        while not self.phone.stopped.is_set():
            frames = await self.phone.read_frames(sequence)
            if frames is None:
                return
            if not frames:
                if time.monotonic() - next_frame > 5:
                    raise LiveError("SIM7600 连续 5 秒未收到音频，请检查 USB Audio 串口")
                await asyncio.sleep(0.01)
                continue
            # If a long stall overran the bridge, resume near live time rather
            # than replaying several seconds of old speech at burst speed.
            if len(frames) > 25:
                frames = frames[-5:]
            for frame in frames:
                if frame["sequence"] != sequence + 1:
                    self.uplink.reset()
                    self.phone.event("phone_audio_gap")
                sequence = frame["sequence"]
                await asyncio.sleep(max(0, next_frame - time.monotonic()))
                next_frame = max(next_frame + 0.02, time.monotonic() + 0.01)
                pcm = self.uplink.feed(base64.b64decode(frame["pcm"], validate=True))
                async with asyncio.timeout(5):
                    await self.provider.send_audio(pcm)

    async def _receive(self):
        async with asyncio.timeout(5):
            await self.provider.greet()
        while not self.phone.stopped.is_set():
            event = await self.provider.receive()
            if event.kind == "closed":
                raise LiveError("全双工语音服务提前结束了会话")
            if event.kind == "interrupt":
                await self.interrupt(manual=False)
            elif event.kind == "audio" and not self.manual_mute:
                self.playback.extend(self.downlink.feed(event.data))
                if len(self.playback) > 16000 * 10:
                    raise LiveError("通话播放积压超过 10 秒，请检查硬件服务")
                self.ready.set()
            elif event.kind in ("user", "assistant"):
                if event.kind == "user":
                    self.manual_mute = False
                if not self.manual_mute:
                    self._transcript(event.kind, event.data)
            elif event.kind == "usage":
                self.phone.live["usage_seconds"] = event.data

    def _transcript(self, role: str, delta: str):
        # The two speakers' deltas can interleave, with no transcript.done.
        self.text[role] = self.text.get(role, "") + delta
        if role in self.flush_timers:
            self.flush_timers[role].cancel()
        self.flush_timers[role] = asyncio.get_running_loop().call_later(0.8, self._flush_text, role)
        if role == "user" and any(
            w in self.text[role] for w in ("停止测试", "挂断电话", "结束通话")
        ):
            self.phone.stopped.set()

    def _flush_text(self, role: str):
        timer = self.flush_timers.pop(role, None)
        if timer:
            timer.cancel()
        text = self.text.pop(role, "").strip()
        if not text:
            return
        task = self.phone.store.get(self.phone.task_id)
        task["messages"].append({"role": role, "content": text, "source": "phone"})
        if role == "user":
            self.phone.live["turns"] += 1
            event = "phone_transcript"
        else:
            task["steps"] += 1
            event = "phone_reply"
        self.phone.store.save(task, event, {"text": text})

    async def interrupt(self, *, manual: bool):
        # The local button suppresses the remainder of this reply until the
        # next caller transcript or server interruption. Never mute the uplink.
        async with self.lock:
            self.manual_mute = manual
            self.playback.clear()
            self.ready.clear()
            self.downlink.reset()
            self.next_write = 0.0
            self._flush_text("assistant")
            await self.phone.clear_playback("manual" if manual else "provider")

    async def _play(self):
        while not self.phone.stopped.is_set():
            await self.ready.wait()
            # Keep only a short lead at the modem. The receive task continues
            # to process cancellation even if playback is rate-limited.
            await asyncio.sleep(max(0, self.next_write - time.monotonic() - 0.06))
            async with self.lock:
                if not self.playback:
                    self.ready.clear()
                    continue
                generation = self.phone.generation
                block = bytes(self.playback[:1280])
                self.next_write = max(self.next_write, time.monotonic()) + len(block) / 16000
                del self.playback[: len(block)]
                if not self.playback:
                    self.ready.clear()
            await self.phone.write_pcm(block, generation)
