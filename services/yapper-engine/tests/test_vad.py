"""Silero v5 input contract, checked with a fake session: no model is downloaded."""

import numpy as np

from src.engine.vad import SileroVAD


class FakeSession:
    def __init__(self):
        self.inputs = []

    def run(self, _outputs, feeds):
        self.inputs.append(feeds["input"][0].copy())
        return np.array([[0.7]], dtype=np.float32), feeds["state"]


def make_vad(monkeypatch):
    monkeypatch.setattr(SileroVAD, "_init_session", lambda self, path: None)
    vad = SileroVAD()
    vad.session = FakeSession()
    return vad


def test_windows_are_contiguous_and_carry_the_previous_64_samples(monkeypatch):
    vad = make_vad(monkeypatch)
    pcm = np.arange(1, 512 * 5 + 1, dtype="<i2")
    for start in range(0, len(pcm), 1280):  # 2.5 windows per chunk, as the HUD and wake word send
        vad.process_chunk(pcm[start : start + 1280].tobytes())

    samples = [np.rint(window * 32768).astype(int) for window in vad.session.inputs]
    assert [len(window) for window in samples] == [576] * 5
    assert not samples[0][:64].any()
    for before, after in zip(samples, samples[1:]):
        assert (after[:64] == before[-64:]).all()
    assert (np.concatenate([window[64:] for window in samples]) == pcm).all()


def test_short_chunks_wait_for_a_full_window_and_reset_forgets_them(monkeypatch):
    vad = make_vad(monkeypatch)
    short = np.ones(400, dtype="<i2").tobytes()
    assert vad.process_chunk(short) == 0.0
    assert vad.session.inputs == []
    assert vad.process_chunk(short) > 0.6
    assert vad.process_chunk(np.ones(10, dtype="<i2").tobytes()) > 0.6  # repeats the last answer

    vad.reset_state()
    assert vad.process_chunk(short) == 0.0
    assert len(vad.session.inputs) == 1
