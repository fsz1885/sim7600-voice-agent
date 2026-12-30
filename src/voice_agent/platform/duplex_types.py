"""A single call per connection. Adapters exchange raw mono PCM16LE, not WAV."""

from dataclasses import dataclass
from typing import Literal, Protocol


class LiveError(RuntimeError):
    """A sanitized error suitable for the local UI and persistent task events."""


@dataclass(frozen=True)
class LiveEvent:
    kind: Literal["audio", "user", "assistant", "interrupt", "usage", "closed"]
    data: bytes | str | float = b""


class DuplexProvider(Protocol):
    input_rate: int
    output_rate: int
    usage_seconds: float

    async def connect(self, instructions: str) -> None:
        """Return only once the server has accepted duplex mode."""
        ...

    async def greet(self) -> None: ...

    async def send_audio(self, pcm: bytes) -> None: ...

    async def receive(self) -> LiveEvent: ...

    async def close(self) -> None: ...
