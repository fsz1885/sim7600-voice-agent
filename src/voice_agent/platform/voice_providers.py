"""Call-scoped voice providers. The original turn-based controller is the default."""

import asyncio
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass

from .duplex_types import DuplexProvider, LiveError

DEFAULT = "legacy"


def _qwen_live():
    try:
        from .qwen_live import QwenLive
    except ImportError:
        raise LiveError("请安装 requirements-local.lock 中的全双工依赖") from None
    return QwenLive.from_env()


@dataclass(frozen=True)
class ProviderSpec:
    label: str
    detail: str
    factory: Callable[[], DuplexProvider]


PROVIDERS = {
    "qwen_live": ProviderSpec(
        "Qwen Audio Live",
        "北京 · 实时通话音频与任务目标会发送至阿里云百炼，按连接时长计费。",
        _qwen_live,
    )
}


def public_providers():
    result = [
        {
            "id": DEFAULT,
            "label": "原方案",
            "ready": True,
            "detail": "本地识别 → 当前文本模型 → 本地语音合成",
        }
    ]
    for name, spec in PROVIDERS.items():
        try:
            spec.factory()  # Local validation only. Never open a socket during discovery.
            ready, detail = True, spec.detail
        except LiveError as exc:
            ready, detail = False, str(exc)
        result.append({"id": name, "label": spec.label, "ready": ready, "detail": detail})
    return {"default": DEFAULT, "providers": result}


def validate_provider(name: str) -> str:
    if name != DEFAULT and name not in PROVIDERS:
        raise ValueError("未知电话语音方案")
    return name


async def close_provider(provider: DuplexProvider):
    with suppress(Exception):
        async with asyncio.timeout(3):
            await provider.close()


async def prepare(provider: DuplexProvider, goal: str, *, incoming: bool = False):
    direction = (
        "正在接听来电，先询问对方的来意" if incoming else "正在外呼，先说明来意并询问是否方便"
    )
    instructions = (
        f"你是中文 AI 电话秘书，{direction}。开场明确表明 AI 身份，告知通话会通过云端处理并转写。"
        "围绕委托目标自然交流，每次只问一个问题，回答简短。听清对方的更正，复核数字和日期。"
        "对方拒绝时停止追问。你只能交谈，不能替用户作出承诺、操作设备或执行交易。"
        f"\n委托目标：{goal}"
    )
    try:
        async with asyncio.timeout(15):
            await provider.connect(instructions)
    except TimeoutError:
        raise LiveError("全双工语音连接超时，请检查网络") from None
    except LiveError:
        raise
    except Exception:
        raise LiveError("全双工语音连接失败，请检查配置和网络") from None
