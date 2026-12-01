"""
제시 그림: 형식·크기 검사와 디스크 저장·읽기 (#508)

교사 발화 행의 structured["picture"] = {"file", "mime"}, 파일은
<SIM_PICTURES_DIR>/<user_id>/<session_id>/<file>. 경로는 이 모듈에서만 만든다.
"""

import base64
import binascii
import re
import struct
import uuid
from pathlib import Path
from typing import NamedTuple

from app.config import settings
from app.services.simulation.errors import SimulationError
from app.utils.logging import get_logger

logger = get_logger(__name__)

MAX_SIDE = 768
EXT = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}
_FILE = re.compile(r"[0-9a-f]{32}\.(?:png|jpg|webp)")


class NewPicture(NamedTuple):
    data: bytes
    mime: str
    file: str


def sniff(data: bytes) -> tuple[str, int, int] | None:
    """(mime, 너비, 높이). 머리글만 읽고 픽셀은 풀지 않는다."""
    if (
        data[:8] == b"\x89PNG\r\n\x1a\n"
        and data[12:16] == b"IHDR"
        and len(data) >= 24
    ):
        return ("image/png", *struct.unpack(">II", data[16:24]))
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
        kind = data[12:16]
        if kind == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
            w, h = struct.unpack("<HH", data[26:30])
            return "image/webp", w & 0x3FFF, h & 0x3FFF
        if kind == b"VP8L" and data[20] == 0x2F:
            bits = int.from_bytes(data[21:25], "little")
            return "image/webp", (bits & 0x3FFF) + 1, (bits >> 14 & 0x3FFF) + 1
        if kind == b"VP8X" and not data[20] & 0x02:  # 움직이는 WebP 제외
            return (
                "image/webp",
                int.from_bytes(data[24:27], "little") + 1,
                int.from_bytes(data[27:30], "little") + 1,
            )
        return None
    if data[:3] == b"\xff\xd8\xff":
        i = 2
        while i + 9 <= len(data):
            if data[i] != 0xFF:
                return None
            marker = data[i + 1]
            if marker == 0xFF:  # 채움 바이트
                i += 1
            elif 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                h, w = struct.unpack(">HH", data[i + 5 : i + 9])
                return "image/jpeg", w, h
            elif marker in (0x01, 0xD8) or 0xD0 <= marker <= 0xD7:
                i += 2
            else:
                i += 2 + int.from_bytes(data[i + 2 : i + 4], "big")
    return None


def parse(b64: str | None) -> NewPicture | None:
    """요청의 base64 → 검사한 그림. 없으면 None, 틀리면 PICTURE_INVALID."""
    if b64 is None:
        return None
    limit = settings.SIM_PICTURE_MAX_BYTES
    # 큰 값을 풀기 전에 길이로 먼저 거른다
    if len(b64) > (limit + 2) // 3 * 4:
        raise SimulationError("PICTURE_INVALID")
    try:
        data = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        raise SimulationError("PICTURE_INVALID") from None
    found = sniff(data)
    if (
        found is None
        or len(data) > limit
        or not all(0 < side <= MAX_SIDE for side in found[1:])
    ):
        raise SimulationError("PICTURE_INVALID")
    mime = found[0]
    return NewPicture(data, mime, f"{uuid.uuid4().hex}.{EXT[mime]}")


def of(u) -> dict | None:
    """교사 행의 그림 정보. 그 밖의 행·그림 없는 행은 None."""
    if u.speaker_type != "teacher":
        return None
    return (u.structured or {}).get("picture")


def path(session, file: str) -> Path | None:
    """저장 경로. 이름이 저장 규칙과 다르면 None (경로 탈출 방지)."""
    if not _FILE.fullmatch(file or ""):
        return None
    # 테스트가 설정을 바꾸므로 호출 때 읽는다
    return (
        Path(settings.SIM_PICTURES_DIR)
        / str(session.user_id)
        / str(session.id)
        / file
    )


def save(session, pic: NewPicture) -> Path:
    target = path(session, pic.file)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(pic.data)
    return target


def read(session, u) -> bytes | None:
    """그 발화의 그림 바이트. 파일이 없으면 None(그 그림만 빼고 진행)."""
    pic = of(u)
    target = path(session, pic["file"]) if pic else None
    if target is None or not target.is_file():
        logger.warning(
            "simulation picture missing (session=%s, utterance=%s)",
            session.id,
            u.id,
        )
        return None
    return target.read_bytes()
