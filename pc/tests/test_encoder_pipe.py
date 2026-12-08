"""Frames reach the encoder through bounded writes; a transient pipe failure is retried, and a real
one says why (the pipe error, and whether the encoder had exited and with which code)."""
import errno
import subprocess

import pytest

from hdrstudio import media


class WinError(OSError):
    """OSError carrying a Windows error code, as raised by a failed WriteFile."""
    def __init__(self, winerror):
        super().__init__(errno.EINVAL, "Insufficient system resources exist to complete the requested service")
        self.winerror = winerror


class Pipe:
    def __init__(self, fail=(), partial=None):
        self.data, self.calls, self.fail, self.partial = bytearray(), [], list(fail), partial

    def write(self, b):
        self.calls.append(len(b))
        if self.fail:
            raise self.fail.pop(0)
        n = min(len(b), self.partial) if self.partial else len(b)   # raw pipes may deliver less than asked
        self.data += bytes(b[:n])
        return n

    def close(self):
        pass


class Proc:
    def __init__(self, stdin, rc=None):
        self.stdin, self.rc = stdin, rc

    def poll(self):
        return self.rc

    def wait(self, timeout=None):
        if self.rc is None:
            raise subprocess.TimeoutExpired("ffmpeg", timeout)
        return self.rc


def encoder(tmp_path, pipe, rc=None):
    enc = object.__new__(media.Encoder)
    enc.proc, enc.frames = Proc(pipe, rc), 0
    enc._log = open(tmp_path / "encoder.log", "ab")
    return enc


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    import time
    monkeypatch.setattr(time, "sleep", lambda s: None)


FRAME = bytes(range(256)) * (3840 * 2160 * 3 // 256)      # one 4K 10-bit frame worth of bytes (~25 MB)


def test_a_4k_frame_is_written_in_bounded_slices(tmp_path):
    pipe = Pipe()
    enc = encoder(tmp_path, pipe)
    enc.write(FRAME[:len(FRAME) // 3 * 2], FRAME[len(FRAME) // 3 * 2:])
    assert bytes(pipe.data) == FRAME and enc.frames == 1
    assert max(pipe.calls) <= media.WRITE_SLICE


def test_partial_writes_lose_and_duplicate_nothing(tmp_path):
    pipe = Pipe(partial=300_001)
    encoder(tmp_path, pipe).write(FRAME[:5_000_000])
    assert bytes(pipe.data) == FRAME[:5_000_000]


@pytest.mark.parametrize("winerror", [1450, 1453, 8, 14])
def test_transient_resource_errors_are_retried(tmp_path, winerror):
    pipe = Pipe(fail=[WinError(winerror)] * 3)
    enc = encoder(tmp_path, pipe)
    enc.write(FRAME[:3_000_000])
    assert bytes(pipe.data) == FRAME[:3_000_000] and enc.frames == 1


def test_persistent_failure_says_the_encoder_was_alive(tmp_path):
    pipe = Pipe(fail=[WinError(1450)] * 100)
    with pytest.raises(RuntimeError) as err:
        encoder(tmp_path, pipe).write(FRAME[:1000])
    msg = str(err.value)
    assert "ما يزال يعمل" in msg and "winerror=1450" in msg


def test_encoder_exit_is_reported_with_its_code(tmp_path):
    pipe = Pipe(fail=[BrokenPipeError(errno.EPIPE, "Broken pipe")])
    enc = encoder(tmp_path, pipe, rc=0xC0000005)
    (tmp_path / "encoder.log").write_text("x265 [error]: something\n", encoding="utf-8")
    with pytest.raises(RuntimeError) as err:
        enc.write(FRAME[:1000])
    msg = str(err.value)
    assert "0xC0000005" in msg and "BrokenPipeError" in msg and "x265 [error]" in msg


def test_a_dead_encoder_is_not_retried(tmp_path):
    pipe = Pipe(fail=[WinError(1450)] * 100)
    with pytest.raises(RuntimeError) as err:
        encoder(tmp_path, pipe, rc=1).write(FRAME[:1000])
    assert len(pipe.calls) == 1 and "خرج بالرمز 1" in str(err.value)


@pytest.mark.parametrize("rc,text", [(0, "0"), (1, "1"), (None, "still running"),
                                     (3221225477, "3221225477 (0xC0000005)"), (-9, "-9 (0xFFFFFFF7)")])
def test_exit_code_text(rc, text):
    assert media.exit_code_text(rc) == text


def test_real_encoder_pipe_round_trip(tmp_path):
    """The real Encoder with an unbuffered pipe still produces a valid file."""
    import shutil
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg not installed")
    from fractions import Fraction
    cfg = media.EncodeConfig(codec="h264", hdr=False, bit_depth=8, width=64, height=64, fps=Fraction(10), crf=20,
                             preset="ultrafast")
    out = tmp_path / "out.mp4"
    enc = media.Encoder(cfg, out, tmp_path / "encoder.log")
    y, c = bytes(64 * 64), bytes(32 * 32)
    for _ in range(10):
        enc.write(y, c, c)
    enc.close()
    assert out.stat().st_size > 0
