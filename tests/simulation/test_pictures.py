"""제시 그림 검사·저장 모듈 (#508)."""

import base64
import struct
import zlib
from types import SimpleNamespace

import pytest

from app.config import settings
from app.services.simulation import pictures
from app.services.simulation.errors import SimulationError


def png(w=4, h=3) -> bytes:
    """회색 한 장짜리 PNG."""

    def chunk(kind, data):
        body = kind + data
        return (
            struct.pack(">I", len(data))
            + body
            + struct.pack(">I", zlib.crc32(body))
        )

    raw = b"".join(b"\x00" + b"\x80" * w for _ in range(h))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def jpeg(w=5, h=7, sof=0xC0) -> bytes:
    """APP0 + SOF 머리글뿐인 JPEG."""
    app0 = (
        b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01" + b"\x00" * 7
    )
    sof_seg = (
        bytes([0xFF, sof])
        + struct.pack(">HBHHB", 17, 8, h, w, 3)
        + b"\x01\x11\x00\x02\x11\x01\x03\x11\x01"
    )
    return b"\xff\xd8" + app0 + sof_seg + b"\xff\xd9"


def webp(kind: bytes, w=6, h=9) -> bytes:
    """VP8 / VP8L / VP8X 머리글뿐인 WebP."""
    if kind == b"VP8 ":
        body = b"\x00\x00\x00\x9d\x01\x2a" + struct.pack("<HH", w, h)
    elif kind == b"VP8L":
        body = b"\x2f" + ((w - 1) | (h - 1) << 14).to_bytes(4, "little")
    else:
        body = (
            b"\x00\x00\x00\x00"
            + (w - 1).to_bytes(3, "little")
            + (h - 1).to_bytes(3, "little")
        )
    body += b"\x00" * 8
    chunk = kind + struct.pack("<I", len(body)) + body
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


@pytest.mark.parametrize(
    "data, expected",
    [
        (png(4, 3), ("image/png", 4, 3)),
        (jpeg(5, 7), ("image/jpeg", 5, 7)),
        (jpeg(5, 7, sof=0xC2), ("image/jpeg", 5, 7)),  # progressive
        (webp(b"VP8 "), ("image/webp", 6, 9)),
        (webp(b"VP8L"), ("image/webp", 6, 9)),
        (webp(b"VP8X"), ("image/webp", 6, 9)),
    ],
)
def test_sniff_reads_type_and_size(data, expected):
    assert pictures.sniff(data) == expected


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"GIF89a\x01\x00\x01\x00\x00\x00\x00;",
        b"%PDF-1.4\n%%EOF\n",
        b'<svg xmlns="http://www.w3.org/2000/svg" width="4" height="3"/>',
        png()[:20],  # 잘린 머리글
        # 움직이는 WebP (VP8X 애니메이션 비트)
        webp(b"VP8X")[:20] + b"\x02" + webp(b"VP8X")[21:],
    ],
)
def test_sniff_rejects_other_bytes(data):
    assert pictures.sniff(data) is None


def test_parse_none_is_no_picture():
    assert pictures.parse(None) is None


def test_parse_accepts_png_and_names_file_by_type():
    pic = pictures.parse(b64(png()))
    assert pic.data == png() and pic.mime == "image/png"
    assert pictures.path(SimpleNamespace(user_id=1, id=2), pic.file)
    assert pic.file.endswith(".png")


@pytest.mark.parametrize(
    "value",
    [
        "",
        "not base64!!",
        b64(b"GIF89a" + b"\x00" * 20),
        b64(png(769, 10)),
        b64(png(10, 769)),
        b64(png(0, 10)),
    ],
)
def test_parse_rejects_invalid(value):
    with pytest.raises(SimulationError) as e:
        pictures.parse(value)
    assert e.value.code == "PICTURE_INVALID"


def test_parse_rejects_over_byte_cap(monkeypatch):
    data = png()
    monkeypatch.setattr(settings, "SIM_PICTURE_MAX_BYTES", len(data) - 1)
    with pytest.raises(SimulationError):
        pictures.parse(b64(data))


@pytest.mark.parametrize(
    "name", ["../x.png", "a" * 32 + ".gif", "A" * 32 + ".png", "x.png", ""]
)
def test_path_rejects_names_outside_pattern(name):
    assert pictures.path(SimpleNamespace(user_id=1, id=2), name) is None


def test_save_and_read_roundtrip(tmp_path):
    session = SimpleNamespace(user_id=3, id=4)
    pic = pictures.parse(b64(png()))
    saved = pictures.save(session, pic)
    assert saved == tmp_path / "simulation_pictures" / "3" / "4" / pic.file
    row = SimpleNamespace(
        id=9,
        speaker_type="teacher",
        structured={
            "source": "user",
            "picture": {"file": pic.file, "mime": pic.mime},
        },
    )
    assert pictures.read(session, row) == png()
    saved.unlink()
    assert pictures.read(session, row) is None


def test_of_reads_only_teacher_rows():
    pic = {"file": "a" * 32 + ".png", "mime": "image/png"}
    assert (
        pictures.of(
            SimpleNamespace(speaker_type="teacher", structured={"picture": pic})
        )
        == pic
    )
    assert (
        pictures.of(
            SimpleNamespace(
                speaker_type="teacher", structured={"source": "user"}
            )
        )
        is None
    )
    assert (
        pictures.of(
            SimpleNamespace(speaker_type="student", structured={"picture": pic})
        )
        is None
    )
    assert (
        pictures.of(SimpleNamespace(speaker_type="teacher", structured=None))
        is None
    )
