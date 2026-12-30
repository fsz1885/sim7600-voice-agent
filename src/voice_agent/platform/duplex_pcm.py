"""Streaming rate conversion for mono, signed 16-bit little-endian call audio."""

from math import gcd

import numpy as np
from scipy.signal import firwin, upfirdn


class PCMResampler:
    """One causal polyphase FIR per direction of a call.

    The filter adds 4 ms of group delay for the 8 kHz telephone paths. It
    needs no look-ahead, and emits no zero-padded tail at packet boundaries.
    Reset the playback instance on barge-in, leaving the caller's stream live.
    """

    def __init__(self, input_rate: int, output_rate: int) -> None:
        if input_rate <= 0 or output_rate <= 0:
            raise ValueError("PCM sample rates must be positive")
        divisor = gcd(input_rate, output_rate)
        self._up = output_rate // divisor
        self._down = input_rate // divisor
        factor = max(self._up, self._down)
        if factor > 1:
            # At 8 kHz this puts the cutoff at 3.7 kHz, leaving a transition
            # band between telephone speech (3.4 kHz) and Nyquist (4 kHz).
            self._taps = self._up * firwin(
                64 * factor + 1, 0.925 / factor, window=("kaiser", 8.6)
            )
            self._overlap = (len(self._taps) - 1 + self._up - 1) // self._up
        self.reset()

    def reset(self) -> None:
        """Discard the filter history, sample phase and any partial sample."""
        self._history = np.empty(0, dtype="<i2")
        self._partial = b""

    def _output_count(self, samples: int) -> int:
        # The first output sample occurs at t=0.
        return (samples * self._up + self._down - 1) // self._down

    def feed(self, data: bytes) -> bytes:
        """Convert all available samples, accepting arbitrary USB packet sizes."""
        data = self._partial + data
        size = len(data) & ~1
        self._partial = data[size:]
        if not size or self._up == self._down:
            return data[:size]

        incoming = np.frombuffer(data, dtype="<i2", count=size // 2)
        block = np.concatenate((self._history, incoming))
        first = self._output_count(len(self._history))
        end = self._output_count(len(block))
        output = upfirdn(self._taps, block, up=self._up, down=self._down)[first:end]

        # Drop only complete groups so the next block's first sample stays
        # aligned to the same decimation grid, even for odd packet sizes.
        groups = max(0, len(block) - self._overlap) // self._down
        self._history = block[groups * self._down :].copy()
        return np.clip(np.rint(output), -32768, 32767).astype("<i2").tobytes()
