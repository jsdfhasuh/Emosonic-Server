"""Synthetic, memory-only recognition protocol vectors shared with Oracle."""

import struct


def wav(samples=64000):
    pcm = b"\x10\x00" * samples
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + len(pcm), b"WAVE", b"fmt ",
        16, 1, 1, 16000, 32000, 2, 16, b"data", len(pcm),
    ) + pcm


def invalid_wavs():
    data = wav()
    yield "too_short", wav(31999)
    yield "too_long", wav(240001)
    yield "truncated", data[:-2]
    yield "header_only", data[:43]
    yield "trailing", data + b"junk"
    yield "odd", (data[:4] + struct.pack("<I", len(data) - 9) + data[8:40]
                  + struct.pack("<I", len(data) - 45) + data[44:-1])
    for name, pos, replacement in (
        ("riff", 0, b"RIFX"), ("declared", 4, b"\x00"), ("wave", 8, b"wv"),
        ("fmt", 12, b"junk"), ("fmt_length", 16, b"\x12"), ("float", 20, b"\x03"),
        ("stereo", 22, b"\x02"), ("sample_rate", 24, b"\x01"),
        ("byte_rate", 28, b"\x01"), ("align", 32, b"\x04"),
        ("bits", 34, b"\x08"), ("extra_chunk", 36, b"LIST"), ("length", 40, b"\x01"),
    ):
        yield name, data[:pos] + replacement + data[pos + len(replacement):]
