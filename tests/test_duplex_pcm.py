"""Offline checks for the telephone and speech-model PCM bridge."""

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("scipy")
from voice_agent.platform.duplex_pcm import PCMResampler  # noqa: E402

RATES = ((8000, 16000), (24000, 8000))


def tone(rate, hz):
    t = np.arange(rate // 4) / rate
    return np.rint(12000 * np.sin(2 * np.pi * hz * t)).astype("<i2").tobytes()


@pytest.mark.parametrize(("source", "target"), RATES)
def test_twenty_ms_frames_do_not_drift(source, target):
    converter = PCMResampler(source, target)
    for _ in range(100):
        frame = converter.feed(bytes(2 * (source // 50)))
        assert frame == bytes(2 * (target // 50))


@pytest.mark.parametrize(("source", "target"), RATES)
def test_fragmented_input_matches_one_shot(source, target):
    rng = np.random.default_rng(123)
    raw = rng.bytes(2 * source)
    expected = PCMResampler(source, target).feed(raw)
    assert len(expected) == 2 * target
    converter = PCMResampler(source, target)
    chunks = []
    pos = 0
    while pos < len(raw):
        size = int(rng.integers(1, 502))
        chunks.append(converter.feed(raw[pos : pos + size]))
        pos += size
    assert b"".join(chunks) == expected


def test_speech_band_gain_and_alias_rejection():
    def rms(source, target, hz):
        raw = PCMResampler(source, target).feed(tone(source, hz))
        signal = np.frombuffer(raw, dtype="<i2").astype(float)
        return np.sqrt(np.mean(signal[target // 50 :] ** 2))

    for source, target in RATES:
        # The pass band must survive, including interpolation gain.
        assert rms(source, target, 3400) == pytest.approx(12000 / np.sqrt(2), abs=150)
    # Unfiltered decimation would fold this 6 kHz tone into 2 kHz.
    assert rms(24000, 8000, 6000) < 8


@pytest.mark.parametrize(("source", "target"), RATES)
def test_barge_in_clears_history_phase_and_half_sample(source, target):
    converter = PCMResampler(source, target)
    converter.feed(tone(source, 900)[:-3])
    converter.reset()
    assert converter.feed(b"") == b""
    fresh = tone(source, 1100)
    assert converter.feed(fresh) == PCMResampler(source, target).feed(fresh)


def test_identity_and_split_little_endian_sample():
    converter = PCMResampler(8000, 8000)
    assert converter.feed(b"\x01") == b""
    assert converter.feed(b"\x80\x10\x00") == b"\x01\x80\x10\x00"


def test_invalid_rate():
    for source, target in ((0, 16000), (24000, -1)):
        with pytest.raises(ValueError):
            PCMResampler(source, target)
