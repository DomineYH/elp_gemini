"""
Gemini API retry helpers.

Wraps blocking Gemini SDK calls with exponential-backoff retry on transient
failures:
- 429 RESOURCE_EXHAUSTED (ClientError) -> GeminiQuotaExhausted -> HTTP 429.
- 5xx server overload (ServerError, e.g. 503 UNAVAILABLE "high demand")
  -> GeminiServerOverloaded -> HTTP 503.
- Connection errors (httpx.TransportError except timeouts, e.g. a dropped
  keep-alive RemoteProtocolError) -> re-raised as-is when exhausted (#368).

After max attempts, raises the mapped exception so the caller can return a
friendly "busy, retry later" response instead of a generic 500 (issue #120).
"""

import functools
import logging
import re
from typing import Callable, TypeVar

import httpx
from google.genai import errors as genai_errors
from sqlalchemy.exc import SQLAlchemyError
from tenacity import (
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Transient server-side status codes worth retrying. ServerError (5xx) from the
# Gen AI backend is generally transient; 503 UNAVAILABLE ("high demand") is the
# common one (issue #120).
_RETRYABLE_SERVER_CODES = {500, 502, 503, 504}


class GeminiQuotaExhausted(Exception):
    """Raised when 429 retries are exhausted."""


class GeminiServerOverloaded(Exception):
    """Raised when transient 5xx (e.g. 503) retries are exhausted."""


def _is_resource_exhausted(exc: BaseException) -> bool:
    if isinstance(exc, genai_errors.ClientError):
        return getattr(exc, "code", None) == 429
    return False


def _is_server_overloaded(exc: BaseException) -> bool:
    if isinstance(exc, genai_errors.ServerError):
        return getattr(exc, "code", None) in _RETRYABLE_SERVER_CODES
    return False


def _is_connection_error(exc: BaseException) -> bool:
    # timeout은 이미 오래 기다린 뒤라 재시도하지 않는다 (#368)
    return isinstance(exc, httpx.TransportError) and not isinstance(
        exc, httpx.TimeoutException
    )


def _is_retryable(exc: BaseException) -> bool:
    return (
        _is_resource_exhausted(exc)
        or _is_server_overloaded(exc)
        or _is_connection_error(exc)
    )


def is_transient_lookup_error(exc: BaseException) -> bool:
    """조회 실패가 일시 오류인지: 재시도 대상, 시간 초과, 모든 5xx, 재시도 소진 뒤의 변환 예외 (#465)."""
    return _is_retryable(exc) or isinstance(
        exc,
        (
            httpx.TimeoutException,
            genai_errors.ServerError,
            GeminiQuotaExhausted,
            GeminiServerOverloaded,
        ),
    )


# str() 에 응답 본문(SDK), 헤더 값(전송), SQL 과 바인딩 값(DB)이 실리는 종류 (#485)
# UnknownApiResponseError 는 APIError 가 아닌 ValueError 인데 글에 응답 본문이 통째로 실린다 (#494)
RAW_TEXT_ERRORS = (
    genai_errors.APIError,
    genai_errors.UnknownApiResponseError,
    httpx.HTTPError,
    SQLAlchemyError,
)


def safe_error_text(exc: BaseException) -> str:
    """응답·저장값·로그에 넣는 오류 글 (#485).

    SDK 오류는 "종류 상태코드", 전송·DB 오류는 종류 이름, 그 밖(앱이 만든 글)은 그대로.
    """
    if isinstance(exc, genai_errors.APIError):
        return f"{type(exc).__name__} {exc.code}"
    if isinstance(exc, RAW_TEXT_ERRORS):
        return type(exc).__name__
    return str(exc)


def safe_exc_info(exc: BaseException) -> bool:
    """logger 의 exc_info= 값: traceback 에 원문이 찍히지 않을 때만 True (#485).

    traceback 은 원인 예외(__cause__, 숨기지 않은 __context__)도 그리므로 끝까지 본다.
    """
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, RAW_TEXT_ERRORS):
            return False
        seen.add(id(exc))
        exc = exc.__cause__ or (
            None if exc.__suppress_context__ else exc.__context__
        )
    return True


# 로그에 싣는 값의 모양: 한도·모델 이름(공백·줄바꿈·= 없음)과 "37s" 꼴 (#497)
_QUOTA_TOKEN = re.compile(r"[A-Za-z0-9_./:-]{1,200}")
_RETRY_DELAY = re.compile(r"[0-9]{1,6}(\.[0-9]{1,9})?s")


def quota_log_text(exc: BaseException) -> str:
    """429 본문에서 고른 로그 글 (#497). 로그에만 쓴다.

    "quotaId=.. quotaMetric=.. model=.. retryDelay=37s" 꼴이며 있는 값만 싣는다.
    429 가 아니거나 실을 값이 없으면 "". 모양이 맞지 않는 값은 그 값만 버리고,
    어떤 본문에도 예외를 내지 않는다. 응답·저장값으로 가는 safe_error_text 와
    GeminiQuotaExhausted 의 글에는 넣지 않는다.
    """
    if not _is_resource_exhausted(exc):
        return ""
    try:
        found: dict[str, list[str]] = {
            "quotaId": [],
            "quotaMetric": [],
            "model": [],
        }
        delay = ""
        seen = 0
        for item in exc.details["error"]["details"]:
            if not isinstance(item, dict):
                continue
            violations = item.get("violations")
            for v in violations if isinstance(violations, list) else []:
                seen += 1
                # 필드끼리 같은 위반에서 오도록 응답 순서로 앞의 3개만 본다 (#497)
                if seen > 3 or not isinstance(v, dict):
                    continue
                dims = v.get("quotaDimensions")
                values = {
                    "quotaId": v.get("quotaId"),
                    "quotaMetric": v.get("quotaMetric"),
                    "model": (
                        dims.get("model") if isinstance(dims, dict) else None
                    ),
                }
                for name, value in values.items():
                    if isinstance(value, str) and _QUOTA_TOKEN.fullmatch(value):
                        found[name].append(value)
            value = item.get("retryDelay")
            if (
                not delay
                and isinstance(value, str)
                and _RETRY_DELAY.fullmatch(value)
            ):
                delay = value
        parts = [
            f"{name}={','.join(values)}"
            for name, values in found.items()
            if values
        ]
        if delay:
            parts.append(f"retryDelay={delay}")
        return " ".join(parts)
    except Exception:
        return ""


def retry_on_resource_exhausted(
    max_attempts: int = 3,
    initial_wait: float = 2.0,
    max_wait: float = 16.0,
    *,
    retry_timeouts: bool = False,
) -> Callable[[Callable[..., T]], Callable[..., T]]:
    """
    Decorator: retry the wrapped sync callable on transient Gemini errors
    (429 RESOURCE_EXHAUSTED, 5xx server overload or a non-timeout connection
    error) with exponential backoff
    (initial_wait, 2x, 4x ... capped at max_wait).
    """

    def should_retry(exc: BaseException) -> bool:
        # 요청별 제한이 짧은 조회(GET)만 timeout도 다시 부른다 (#464)
        return _is_retryable(exc) or (
            retry_timeouts and isinstance(exc, httpx.TimeoutException)
        )

    def decorator(fn: Callable[..., T]) -> Callable[..., T]:
        @functools.wraps(fn)
        def wrapper(*args, **kwargs) -> T:
            tenacity_retry = retry(
                retry=retry_if_exception(should_retry),
                stop=stop_after_attempt(max_attempts),
                wait=(
                    wait_exponential(multiplier=initial_wait, max=max_wait)
                    if initial_wait > 0
                    else wait_exponential(multiplier=0, max=0)
                ),
                reraise=True,
            )
            try:
                return tenacity_retry(fn)(*args, **kwargs)
            except genai_errors.ClientError as e:
                if _is_resource_exhausted(e):
                    # str(e) 는 응답 본문 전체다. 종류와 상태 코드만 남긴다 (#484)
                    label = f"{type(e).__name__} {e.code}"
                    quota = quota_log_text(e)
                    logger.error(
                        "Gemini 429 RESOURCE_EXHAUSTED after %d attempts: %s",
                        max_attempts,
                        f"{label} {quota}" if quota else label,
                    )
                    raise GeminiQuotaExhausted(label) from None
                raise
            except genai_errors.ServerError as e:
                if _is_server_overloaded(e):
                    label = f"{type(e).__name__} {e.code}"
                    logger.error(
                        "Gemini 5xx server overload after %d attempts: %s",
                        max_attempts,
                        label,
                    )
                    raise GeminiServerOverloaded(label) from None
                raise

        return wrapper

    return decorator
