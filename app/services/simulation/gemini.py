"""
시뮬레이션의 유일한 Gemini 호출 지점 (PLAN 2.3).

호출부는 `from app.services.simulation import gemini` 후
`gemini.call_structured(...)`로 부른다(테스트가 이 함수 하나만 바꾼다).
"""

import asyncio
import time
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal

import httpx
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel, ValidationError

from app.config import settings
from app.services.simulation.errors import SimulationError
from app.utils.gemini_retry import (
    GeminiQuotaExhausted,
    GeminiServerOverloaded,
    retry_on_resource_exhausted,
)
from app.utils.logging import get_logger

logger = get_logger(__name__)

Kind = Literal["phase_split", "adapt", "student", "feedback"]
TEMPERATURE = 1.0


@dataclass(frozen=True)
class LLMResult:
    parsed: BaseModel | None
    text: str
    model: str
    temperature: float
    latency_ms: int
    # 프롬프트가 차단됨(prompt_feedback.block_reason) (#508)
    blocked: bool = False


@lru_cache(maxsize=1)
def _client() -> genai.Client:
    return genai.Client(
        api_key=settings.GOOGLE_API_KEY,
        http_options=types.HttpOptions(
            api_version="v1beta",
            timeout=settings.GEMINI_HTTP_TIMEOUT_MS,
        ),
    )


def parse_structured(schema: type[BaseModel], text: str | None):
    """깨진 JSON·스키마 불일치 → None."""
    try:
        return schema.model_validate_json(text or "")
    except ValidationError:
        return None


def _reason(response) -> str:
    """빈·잘린 응답의 사유. enum 이름과 후보 수만 남긴다(원문·프롬프트·finish_message 제외) (#409)."""
    candidates = getattr(response, "candidates", None) or []
    block = getattr(
        getattr(response, "prompt_feedback", None), "block_reason", None
    )
    finish = (
        getattr(candidates[0], "finish_reason", None) if candidates else None
    )
    return "block_reason=%s, finish_reason=%s, candidates=%d" % (
        getattr(block, "name", block),
        getattr(finish, "name", finish),
        len(candidates),
    )


def _warn_rejected(kind, persona_key, schema, text: str, reason: str) -> None:
    """spec_dev 8: 필드 경로·메시지·길이와 차단·종료 사유·후보 수만 남긴다(원문·프롬프트 제외)."""
    try:
        schema.model_validate_json(text)
        return
    except ValidationError as e:
        errors = "; ".join(
            f"{'.'.join(map(str, err['loc'])) or '<root>'}: {err['msg']}"
            for err in e.errors(include_input=False, include_url=False)
        )
    logger.warning(
        "simulation %s output rejected (persona_key=%s, len=%d, %s): %s",
        kind,
        persona_key,
        len(text),
        reason,
        errors,
    )


def call_structured(
    kind: Kind,
    *,
    system: str,
    user: str,
    schema: type[BaseModel],
    persona_key: str | None = None,
    images: list[tuple[str, bytes, str]] = (),
) -> LLMResult:
    """kind·persona_key는 가짜 픽스처와 로그용. images = (라벨, 바이트, MIME).

    GeminiQuotaExhausted / GeminiServerOverloaded는 그대로 올린다.
    """
    # 그림이 붙은 호출만 이미지 모델·thinking·짧은 시간 제한으로 보낸다 (#507, #508)
    model = (
        settings.GEMINI_SIM_IMAGE_MODEL if images else settings.GEMINI_SIM_MODEL
    )
    contents, extra = user, {}
    if images:
        contents = [user]
        for label, data, mime in images:
            contents += [
                label,
                types.Part.from_bytes(data=data, mime_type=mime),
            ]
        extra = {
            "thinking_config": types.ThinkingConfig(
                thinking_level=settings.GEMINI_SIM_IMAGE_THINKING
            ),
            "http_options": types.HttpOptions(
                timeout=settings.GEMINI_SIM_IMAGE_TIMEOUT_MS
            ),
        }

    # 그림 호출만 시간 초과를 한 번 다시 부른다. 429·5xx 3회와 따로 센다 (#515)
    timeout_retries = 1 if images else 0

    @retry_on_resource_exhausted(
        max_attempts=3, initial_wait=2.0, max_wait=16.0
    )
    def _generate():
        nonlocal timeout_retries
        # 첫 호출 lru_cache 경합의 미캐시 Client가 호출 중 닫히지 않게 참조를 잡아 둔다 (#275)
        client = _client()
        while True:
            try:
                return client.models.generate_content(
                    model=model,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=system,
                        temperature=TEMPERATURE,
                        response_mime_type="application/json",
                        response_schema=schema,
                        **extra,
                    ),
                )
            except httpx.TimeoutException as e:
                if not timeout_retries:
                    raise
                timeout_retries -= 1
                # str(e)에는 응답 머리글이 실릴 수 있어 종류만 남긴다
                logger.warning(
                    "simulation %s picture call %s, retrying once (persona_key=%s)",
                    kind,
                    type(e).__name__,
                    persona_key,
                )

    started = time.perf_counter()
    response = _generate()
    latency_ms = int((time.perf_counter() - started) * 1000)
    text = response.text or ""
    parsed = response.parsed
    if not isinstance(parsed, schema):
        parsed = parse_structured(schema, text)
        if parsed is None:
            _warn_rejected(kind, persona_key, schema, text, _reason(response))
    return LLMResult(
        parsed=parsed,
        text=text,
        model=model,
        temperature=TEMPERATURE,
        latency_ms=latency_ms,
        blocked=bool(
            getattr(
                getattr(response, "prompt_feedback", None), "block_reason", None
            )
        ),
    )


async def call_many(calls: list[dict]) -> list[LLMResult]:
    """call_structured 여러 개를 병렬로. 오류 정책(PLAN 2.3):

    하나라도 한도 초과 → RESOURCE_EXHAUSTED, 아니면 과부하 → MODEL_OVERLOADED,
    아니면 timeout → MODEL_TIMEOUT, 그 밖의 전송 오류 → MODEL_UNAVAILABLE.
    """
    results = await asyncio.gather(
        *(asyncio.to_thread(call_structured, **kw) for kw in calls),
        return_exceptions=True,
    )
    errors = [r for r in results if isinstance(r, BaseException)]
    if any(isinstance(e, GeminiQuotaExhausted) for e in errors):
        raise SimulationError("RESOURCE_EXHAUSTED")
    if any(isinstance(e, GeminiServerOverloaded) for e in errors):
        raise SimulationError("MODEL_OVERLOADED")
    timeouts = [e for e in errors if isinstance(e, httpx.TimeoutException)]
    # TimeoutException 도 TransportError 하위라 timeout을 먼저 고른다
    transport = [e for e in errors if isinstance(e, httpx.TransportError)]
    if transport:
        e = (timeouts or transport)[0]
        # str(e) can carry raw response header lines (h11), so log the class only
        logger.warning(
            "simulation call_many %s (failed %d/%d)",
            type(e).__name__,
            len(errors),
            len(calls),
        )
        raise SimulationError(
            "MODEL_TIMEOUT" if timeouts else "MODEL_UNAVAILABLE"
        )
    unreadable = [
        r
        for r, kw in zip(results, calls)
        if kw.get("images")
        and isinstance(r, genai_errors.ClientError)
        and r.code == 400
    ]
    if unreadable:
        # 머리는 맞고 몸이 깨진 그림을 Gemini가 400으로 거절한다. 종류와 코드만 남긴다 (#508)
        logger.warning(
            "simulation call_many picture rejected: %s %s (failed %d/%d)",
            type(unreadable[0]).__name__,
            unreadable[0].code,
            len(errors),
            len(calls),
        )
        raise SimulationError("PICTURE_UNREADABLE")
    if errors:
        raise errors[0]
    return results
