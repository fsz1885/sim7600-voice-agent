"""SIM7600 call lifecycle shared by turn-based and full-duplex speech."""

import asyncio
import base64
import io
import json
import time
import uuid
import wave
from collections import deque
from pathlib import Path

import httpx
import numpy as np
from scipy.signal import resample_poly

from . import voice_providers
from .duplex_call import DuplexCall


def pcm_wav(pcm, rate=8000):
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)
    return out.getvalue()


def downsample(wav_bytes):
    from math import gcd

    with wave.open(io.BytesIO(wav_bytes), "rb") as wav:
        if wav.getnchannels() != 1 or wav.getsampwidth() != 2:
            raise ValueError("TTS must produce mono PCM16")
        rate = wav.getframerate()
        samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2").astype(np.float32)
    factor = gcd(rate, 8000)
    samples = resample_poly(samples, 8000 // factor, rate // factor)
    return np.clip(samples, -32768, 32767).astype("<i2").tobytes()


class Endpoint:
    """Conservative energy endpoint detector; 200ms onset and 800ms silence.

    No AEC claim: modem echo/noise and real-world interruptions need evaluation.
    """

    def __init__(self, threshold=0.003):
        self.threshold = threshold
        self.reset()

    def reset(self):
        self.pre = deque(maxlen=15)
        self.frames = []
        self.voiced = 0
        self.silence = 0
        self.active = False

    def feed(self, frame):
        samples = np.frombuffer(frame, dtype="<i2").astype(np.float32) / 32768
        voice = np.sqrt(np.mean(samples * samples)) >= self.threshold
        onset = False
        if not self.active:
            self.pre.append(frame)
            self.voiced = self.voiced + 1 if voice else 0
            if self.voiced >= 10:
                self.active = True
                self.frames = list(self.pre)
                onset = True
        else:
            self.frames.append(frame)
            self.silence = 0 if voice else self.silence + 1
            if self.silence >= 40 or len(self.frames) >= 1000:
                pcm = b"".join(self.frames)
                self.reset()
                return onset, pcm
        return onset, None


class PhoneController:
    def __init__(self, store, model, tools, speech, root, hardware_url, key_file):
        self.store, self.model, self.tools, self.speech = store, model, tools, speech
        self.root, self.url, self.key_file = Path(root), hardware_url, Path(key_file)
        self.job = None
        self.task_id = None
        self.live = {"status": "idle"}
        self.stopped = asyncio.Event()
        self.play_job = None
        self.response_job = None
        self.client = None
        self.generation = 0
        self.turn_version = 0
        self._cancellable = False
        self.duplex = None
        self.connected_at = None

    def start(
        self,
        number,
        goal,
        seconds=120,
        *,
        task_id=None,
        attached=False,
        voice_provider=voice_providers.DEFAULT,
        prepared=None,
    ):
        if self.job and not self.job.done():
            raise ValueError("已有电话正在进行")
        if not self.key_file.is_file():
            raise ValueError("缺少硬件服务密钥")
        self.stopped = asyncio.Event()
        if attached and not task_id:
            raise ValueError("接管通话需要原任务 ID")
        task = self.store.get(task_id) if task_id else None
        if task:
            voice_provider = task.get("voice_provider", voice_providers.DEFAULT)
        voice_providers.validate_provider(voice_provider)
        provider = prepared
        if voice_provider != voice_providers.DEFAULT and provider is None:
            provider = voice_providers.PROVIDERS[voice_provider].factory()
        if task is None:
            task = self.store.create(goal, [number], voice_provider=voice_provider)
        self.connected_at = None
        self.duplex = None
        self.play_job = self.response_job = None
        task["status"] = "running"
        task["channel"] = "sim7600"
        self.store.save(
            task, "phone_start", {"max_seconds": seconds, "voice_provider": voice_provider}
        )
        if attached:
            task["messages"].append(
                {
                    "role": "assistant",
                    "content": "电话操作已提交，正在连接实时语音；接通后会自动交谈。",
                }
            )
            self.store.save(task, "phone_handoff")
        self.task_id = task["id"]
        self.live = {
            "status": "preparing",
            "task_id": task["id"],
            "number": number,
            "voice_provider": voice_provider,
            "first_audio_ms": None,
            "interruptions": 0,
            "turns": 0,
            "sent_bytes": 0,
            "received_bytes": 0,
        }
        self.job = asyncio.create_task(
            self.run(
                number, seconds, attached=attached, provider=provider, ready=prepared is not None
            )
        )
        return task

    def event(self, event, **payload):
        self.store.save(self.store.get(self.task_id), event, payload)

    async def request(self, path, body=None):
        if body is None:
            response = await self.client.get(self.url + path)
        else:
            response = await self.client.post(self.url + path, json=body)
        response.raise_for_status()
        return response.json()

    def operation(self):
        return {"owner": self.task_id, "execution_id": uuid.uuid4().hex}

    async def interrupt(self, *, manual=True):
        if self.duplex:
            await self.duplex.interrupt(manual=manual)
            return
        self.turn_version += 1
        for job in (self.play_job, self.response_job):
            if job and job is not asyncio.current_task() and not job.done():
                job.cancel()
                try:
                    await job
                except asyncio.CancelledError:
                    pass
        self.play_job = None
        await self.clear_playback("manual" if manual else "endpoint")

    async def clear_playback(self, source):
        if self.client and self.live["status"] == "active":
            previous, self.generation = self.generation, -1
            try:
                result = await self.request("/audio/interrupt", self.operation())
                self.generation = result["generation"]
            except BaseException:
                self.generation = previous
                raise
        self.live["interruptions"] += 1
        self.event("phone_interrupted", source=source)

    async def stop(self):
        # Never cancel before run() has installed its cleanup guard, or while
        # the hardware/remote session is already being released.
        if not self.stopped.is_set():
            self.stopped.set()
            if self._cancellable and self.job and not self.job.done():
                self.job.cancel()
        if self.job and not self.job.done():
            await asyncio.shield(self.job)

    async def write_pcm(self, pcm, generation):
        for offset in range(0, len(pcm), 1600):
            while not self.stopped.is_set() and self.generation == generation:
                response = await self.client.post(
                    self.url + "/audio/write",
                    json={
                        "owner": self.task_id,
                        "generation": generation,
                        "pcm": base64.b64encode(pcm[offset : offset + 1600]).decode(),
                    },
                )
                if self.generation != generation:
                    return
                if response.status_code == 429:
                    await asyncio.sleep(0.1)
                    continue
                response.raise_for_status()
                if self.live["first_audio_ms"] is None:
                    elapsed = round((time.monotonic() - self.connected_at) * 1000)
                    self.live["first_audio_ms"] = elapsed
                    self.event("phone_first_audio", elapsed_ms=elapsed)
                break
            if self.stopped.is_set() or generation != self.generation:
                return

    async def play(self, pcm):
        await self.write_pcm(pcm, self.generation)
        while not self.stopped.is_set():
            state = await self.request(f"/audio/frames?owner={self.task_id}&after=2147483647")
            if state["queued_frames"] == 0:
                return
            await asyncio.sleep(0.05)

    async def reply(self, pcm, version):
        try:
            folder = self.root / "audio"
            folder.mkdir(exist_ok=True)
            name = uuid.uuid4().hex + ".wav"
            audio = pcm_wav(pcm)
            (folder / name).write_bytes(audio)
            self.event("phone_capture", audio=name, duration=len(pcm) / 16000)
            started = time.monotonic()
            text = await asyncio.to_thread(self.speech.transcribe, audio)
            if self.stopped.is_set() or version != self.turn_version:
                return
            self.live["turns"] += 1
            task = self.store.get(self.task_id)
            task["messages"].append(
                {"role": "user", "content": text, "audio": name, "source": "phone"}
            )
            self.store.save(
                task,
                "phone_transcript",
                {"text": text, "audio": name, "seconds": time.monotonic() - started},
            )
            if any(word in text for word in ("停止测试", "挂断电话", "结束通话")):
                self.stopped.set()
                return
            task["goal"] += "\n当前为电话实时对话，每次回复最多60字，直接与对端交流。不要说工具名。"
            # In this first live path, only non-telephone tools are available to the model.
            catalog = [t for t in self.tools.catalog() if not t["name"].startswith("phone.")]
            started = time.monotonic()
            for _ in range(3):
                action = await asyncio.wait_for(
                    self.model.decide(task, catalog), getattr(self.model, "request_timeout", 60)
                )
                if action.action != "call_tool":
                    break
                if action.tool.startswith("phone."):
                    raise ValueError("Phone control is owned by the voice session")
                result = await self.tools.execute(
                    action.tool, action.arguments, self.task_id, uuid.uuid4().hex
                )
                task["messages"].append(
                    {
                        "role": "tool",
                        "name": action.tool,
                        "content": json.dumps(result, ensure_ascii=False),
                    }
                )
            else:
                raise ValueError("Phone tool step limit reached")
            if self.stopped.is_set() or version != self.turn_version:
                return
            current = self.store.get(self.task_id)
            current["messages"].append({"role": "assistant", "content": action.message})
            current["steps"] += 1
            self.store.save(
                current,
                "phone_reply",
                {"text": action.message, "llm_seconds": time.monotonic() - started},
            )
            output = await asyncio.to_thread(self.speech.synthesize, action.message[:400])
            if self.stopped.is_set() or version != self.turn_version:
                return
            output_name = uuid.uuid4().hex + ".wav"
            (folder / output_name).write_bytes(output)
            self.event("phone_tts", audio=output_name)
            self.play_job = asyncio.create_task(self.play(downsample(output)))
            await self.play_job
            if action.action in {"complete", "fail"}:
                self.stopped.set()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.event("phone_turn_error", error=type(exc).__name__)

    async def read_frames(self, sequence):
        try:
            state = await self.request(f"/audio/frames?owner={self.task_id}&after={sequence}")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 409:
                status = await self.request("/status")
                if not status["calls"]:
                    self.event("phone_remote_hangup")
                    return None
            raise
        self.live.update(sent_bytes=state["sent_bytes"], received_bytes=state["received_bytes"])
        if state["error"]:
            raise OSError("PCM serial connection failed")
        return state["frames"]

    async def run_legacy(self, greeting, seconds):
        self.play_job = asyncio.create_task(self.play(downsample(greeting)))
        endpoint, sequence = Endpoint(), 0
        deadline = time.monotonic() + seconds
        while not self.stopped.is_set() and time.monotonic() < deadline:
            frames = await self.read_frames(sequence)
            if frames is None:
                break
            if self.play_job and self.play_job.done() and not self.play_job.cancelled():
                self.play_job.result()
            for frame in frames:
                if frame["sequence"] != sequence + 1:
                    endpoint.reset()
                    self.event("phone_audio_gap")
                sequence = frame["sequence"]
                onset, utterance = endpoint.feed(base64.b64decode(frame["pcm"]))
                if onset:
                    await self.interrupt(manual=False)
                if utterance:
                    self.response_job = asyncio.create_task(
                        self.reply(utterance, self.turn_version)
                    )
            await asyncio.sleep(0.05)

    async def run(self, number, seconds, *, attached, provider, ready):
        self._cancellable = True
        cleanup_failed = False
        try:
            if self.stopped.is_set():
                raise asyncio.CancelledError
            if provider is None:
                greeting = await asyncio.to_thread(
                    self.speech.synthesize,
                    "您好，这里是语音助手测试，我会记录测试音频。请问您能听清我的声音吗？",
                )
                await asyncio.to_thread(self.speech.transcribe, greeting)
            elif not ready:
                await voice_providers.prepare(
                    provider, self.store.get(self.task_id)["goal"], incoming=not number
                )
            if self.stopped.is_set():
                raise asyncio.CancelledError
            async with httpx.AsyncClient(
                timeout=20,
                trust_env=False,
                headers={
                    "Authorization": "Bearer " + self.key_file.read_text(encoding="utf-8").strip()
                },
            ) as client:
                self.client = client
                try:
                    if not attached:
                        await self.request("/dial", {**self.operation(), "number": number})
                    self.live["status"] = "dialing"
                    self.event("phone_dialing")
                    deadline = time.monotonic() + 45
                    while time.monotonic() < deadline:
                        state = await self.request("/status")
                        if any(c["status"] == 0 for c in state["calls"]):
                            break
                        if not state["calls"]:
                            raise RuntimeError("对方未接听或通话已结束")
                        await asyncio.sleep(0.5)
                    else:
                        raise TimeoutError("接听等待超时")
                    state = await self.request("/audio/start", self.operation())
                    self.generation = state["generation"]
                    self.connected_at = time.monotonic()
                    self.live["status"] = "active"
                    self.event("phone_connected")
                    if provider is None:
                        await self.run_legacy(greeting, seconds)
                    else:
                        self.duplex = DuplexCall(self, provider)
                        await self.duplex.run(seconds)
                finally:
                    self._cancellable = False
                    self.stopped.set()
                    self.live["status"] = "stopping"
                    for job in (self.play_job, self.response_job):
                        if job:
                            if not job.done():
                                job.cancel()
                            try:
                                await job
                            except (asyncio.CancelledError, Exception):
                                pass
                    try:
                        await self.request("/hangup", self.operation())
                        self.event("phone_released")
                    except Exception:
                        cleanup_failed = True
        except asyncio.CancelledError:
            self.live["status"] = "stopped"
        except Exception as exc:
            self.live.update(
                status="error",
                error=(str(exc) or "电话或语音服务超时")
                if isinstance(exc, (RuntimeError, TimeoutError))
                else type(exc).__name__,
            )
            self.event("phone_error", error=self.live["error"])
        finally:
            self._cancellable = False
            # Attached calls already exist during prewarm; release even if prewarm fails.
            if attached and self.client is None:
                try:
                    await self.tools.execute("phone.hangup", {}, self.task_id, uuid.uuid4().hex)
                    self.event("phone_released")
                except Exception:
                    cleanup_failed = True
            if cleanup_failed:
                message = "电话释放未确认，请检查 SIM7600 实际通话状态"
                self.live.update(status="error", error=message)
                self.event("phone_cleanup_failed", message=message)
            self.client = None
            self.duplex = None
            if provider is not None:
                await voice_providers.close_provider(provider)
                self.live["usage_seconds"] = provider.usage_seconds
            if self.live["status"] not in {"error", "stopped"}:
                self.live["status"] = "ended"
            task = self.store.get(self.task_id)
            task["status"] = "failed" if self.live["status"] == "error" else "completed"
            task["result"] = self.live.get(
                "error", "电话测试结束，请结合通话转写与事件评估任务完成情况。"
            )
            self.store.save(task, "phone_ended", dict(self.live))
