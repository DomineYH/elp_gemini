import logging
from unittest.mock import MagicMock

import httpx
import pytest
from google.genai import errors as genai_errors
from sqlalchemy.exc import IntegrityError

from app.services.criteria_alias_map_service import AliasMapParseError
from app.utils.gemini_retry import (
    GeminiQuotaExhausted,
    GeminiServerOverloaded,
    is_transient_lookup_error,
    quota_log_text,
    retry_on_resource_exhausted,
    safe_error_text,
    safe_exc_info,
)


def _make_429():
    # google-genai ClientError signature: (code, response_json, response)
    return genai_errors.ClientError(
        429,
        {
            "error": {
                "code": 429,
                "message": "Failed to embed content.",
                "status": "RESOURCE_EXHAUSTED",
            }
        },
        MagicMock(),
    )


def _make_503():
    # google-genai ServerError signature: (code, response_json, response)
    return genai_errors.ServerError(
        503,
        {
            "error": {
                "code": 503,
                "message": "high demand.",
                "status": "UNAVAILABLE",
            }
        },
        MagicMock(),
    )


def test_retries_on_429_then_succeeds():
    calls = {"n": 0}

    @retry_on_resource_exhausted(max_attempts=3, initial_wait=0.0)
    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise _make_429()
        return "ok"

    assert flaky() == "ok"
    assert calls["n"] == 3


def test_raises_gemini_quota_exhausted_after_max_attempts():
    @retry_on_resource_exhausted(max_attempts=2, initial_wait=0.0)
    def always_429():
        raise _make_429()

    with pytest.raises(GeminiQuotaExhausted):
        always_429()


def test_passes_through_non_429_errors():
    @retry_on_resource_exhausted(max_attempts=3, initial_wait=0.0)
    def boom():
        raise ValueError("nope")

    with pytest.raises(ValueError):
        boom()


def test_retries_on_503_then_succeeds():
    """전이성 503(모델 과부하)도 백오프 재시도 후 성공해야 한다 (#120)."""
    calls = {"n": 0}

    @retry_on_resource_exhausted(max_attempts=3, initial_wait=0.0)
    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise _make_503()
        return "ok"

    assert flaky() == "ok"
    assert calls["n"] == 3


def test_raises_gemini_server_overloaded_after_max_attempts():
    """503 재시도 소진 시 GeminiServerOverloaded 로 변환된다 (#120)."""

    @retry_on_resource_exhausted(max_attempts=2, initial_wait=0.0)
    def always_503():
        raise _make_503()

    with pytest.raises(GeminiServerOverloaded):
        always_503()


def test_retries_on_transport_error_then_succeeds():
    """끊긴 연결(RemoteProtocolError)도 재시도한다 (#368)."""
    calls = {"n": 0}

    @retry_on_resource_exhausted(max_attempts=3, initial_wait=0.0)
    def flaky():
        calls["n"] += 1
        if calls["n"] < 2:
            raise httpx.RemoteProtocolError("Server disconnected")
        return "ok"

    assert flaky() == "ok"
    assert calls["n"] == 2


def test_transport_error_is_reraised_after_max_attempts():
    calls = {"n": 0}

    @retry_on_resource_exhausted(max_attempts=3, initial_wait=0.0)
    def always_disconnect():
        calls["n"] += 1
        raise httpx.ConnectError("refused")

    with pytest.raises(httpx.ConnectError):
        always_disconnect()
    assert calls["n"] == 3


def test_timeout_is_not_retried():
    """timeout은 TransportError 하위지만 재시도하지 않는다 (#368)."""
    calls = {"n": 0}

    @retry_on_resource_exhausted(max_attempts=3, initial_wait=0.0)
    def slow():
        calls["n"] += 1
        raise httpx.ReadTimeout("timed out")

    with pytest.raises(httpx.ReadTimeout):
        slow()
    assert calls["n"] == 1


def test_timeout_is_retried_when_opted_in():
    """retry_timeouts=True 면 timeout도 다시 부르고, 소진되면 그대로 올린다 (#464)."""
    calls = {"n": 0}

    @retry_on_resource_exhausted(
        max_attempts=3, initial_wait=0.0, retry_timeouts=True
    )
    def slow():
        calls["n"] += 1
        raise httpx.ReadTimeout("timed out")

    with pytest.raises(httpx.ReadTimeout):
        slow()
    assert calls["n"] == 3


def test_opted_in_timeout_once_then_succeeds():
    calls = {"n": 0}

    @retry_on_resource_exhausted(initial_wait=0.0, retry_timeouts=True)
    def flaky():
        calls["n"] += 1
        if calls["n"] < 2:
            raise httpx.ReadTimeout("timed out")
        return "ok"

    assert flaky() == "ok"
    assert calls["n"] == 2


@pytest.mark.parametrize(
    "error_cls, code, transient",
    [
        (genai_errors.ServerError, 520, True),
        (genai_errors.ClientError, 400, False),
    ],
)
def test_transient_lookup_error_any_5xx(error_cls, code, transient):
    exc = error_cls(
        code, {"error": {"code": code, "message": "x"}}, MagicMock()
    )
    assert is_transient_lookup_error(exc) is transient


@pytest.mark.parametrize(
    "error_cls, code, raised",
    [
        (genai_errors.ClientError, 429, GeminiQuotaExhausted),
        (genai_errors.ServerError, 503, GeminiServerOverloaded),
    ],
    ids=["429", "503"],
)
def test_exhausted_error_keeps_sdk_text_out_of_log_and_message(
    caplog, error_cls, code, raised
):
    """소진 로그와 올라가는 예외에는 종류와 상태 코드만 남는다 (#484)."""
    marker = "sensitive-marker"
    body = {"error": {"code": code, "message": marker, "status": marker}}

    @retry_on_resource_exhausted(max_attempts=2, initial_wait=0.0)
    def always_fails():
        raise error_cls(code, body, MagicMock())

    with caplog.at_level("DEBUG"):
        with pytest.raises(raised) as excinfo:
            always_fails()
        # 호출부의 exc_info=True 로거가 그리는 traceback 에도 원문이 없어야 한다
        logging.getLogger("caller").error("failed", exc_info=excinfo.value)

    exc = excinfo.value
    label = f"{error_cls.__name__} {code}"
    assert str(exc) == label
    assert exc.__cause__ is None
    assert exc.__suppress_context__ is True
    assert marker not in caplog.text
    (record,) = [
        r for r in caplog.records if r.name == "app.utils.gemini_retry"
    ]
    assert record.levelname == "ERROR"
    assert record.getMessage().endswith(f"after 2 attempts: {label}")


def _chained(cause, *, suppress=False, explicit=False):
    """cause 를 처리하다 올린 앱 예외. traceback 에 cause 가 함께 찍힌다."""
    try:
        try:
            raise cause
        except Exception as e:
            if suppress:
                raise RuntimeError("app text") from None
            if explicit:
                raise RuntimeError("app text") from e
            raise RuntimeError("app text")
    except RuntimeError as wrapped:
        return wrapped


_MARKER = "sensitive-marker"
_SDK_BODY = {"error": {"code": 403, "message": _MARKER, "status": _MARKER}}


@pytest.mark.parametrize(
    "make, text, traceback_ok",
    [
        (lambda: httpx.ConnectError(_MARKER), "ConnectError", False),
        (lambda: httpx.ReadTimeout(_MARKER), "ReadTimeout", False),
        (
            lambda: httpx.LocalProtocolError(
                f"Illegal header value b'{_MARKER}'"
            ),
            "LocalProtocolError",
            False,
        ),
        (
            lambda: genai_errors.ClientError(403, _SDK_BODY),
            "ClientError 403",
            False,
        ),
        (
            lambda: genai_errors.ServerError(520, _SDK_BODY),
            "ServerError 520",
            False,
        ),
        (
            # APIError 가 아닌 ValueError 인데 글이 응답 본문이다 (#494)
            lambda: genai_errors.UnknownApiResponseError(
                f"Failed to parse response as JSON. Raw response: {_MARKER}"
            ),
            "UnknownApiResponseError",
            False,
        ),
        (
            # 글에 SQL 과 바인딩 값이 들어간다
            lambda: IntegrityError(
                "INSERT INTO t VALUES (?)", (_MARKER,), Exception(_MARKER)
            ),
            "IntegrityError",
            False,
        ),
        # 앱이 만든 글은 그대로 두고 traceback 도 남긴다
        (lambda: RuntimeError("cloud 503"), "cloud 503", True),
        (
            lambda: GeminiServerOverloaded("ServerError 503"),
            "ServerError 503",
            True,
        ),
        (
            lambda: AliasMapParseError(
                "stores/s/documents/a", ValueError("bad")
            ),
            "alias_map parse failed for stores/s/documents/a: bad",
            True,
        ),
        # 앱 예외라도 원인으로 원문 예외가 함께 찍히면 traceback 을 뺀다
        (
            lambda: _chained(httpx.ReadTimeout(_MARKER), explicit=True),
            "app text",
            False,
        ),
        (
            lambda: _chained(genai_errors.ClientError(403, _SDK_BODY)),
            "app text",
            False,
        ),
        (
            lambda: _chained(httpx.ReadTimeout(_MARKER), suppress=True),
            "app text",
            True,
        ),
    ],
)
def test_safe_error_text_and_exc_info(caplog, make, text, traceback_ok):
    """응답·저장값·로그에 쓰는 글과 traceback 여부 (#485)."""
    exc = make()

    assert safe_error_text(exc) == text
    assert safe_exc_info(exc) is traceback_ok

    # 호출부가 쓰는 모양 그대로 찍어 본다
    try:
        raise exc
    except Exception as e:
        logging.getLogger("caller").error(
            "failed: %s", safe_error_text(e), exc_info=safe_exc_info(e)
        )
    assert _MARKER not in caplog.text
    assert ("Traceback" in caplog.text) is traceback_ok


# --- 429 로그에 한도 이름·모델·권장 대기만 덧붙인다 (#497) -------------------

_QUOTA_ID = "GenerateContentInputTokensPerModelPerMinute-PaidTier"
_QUOTA_METRIC = (
    "generativelanguage.googleapis.com/"
    "generate_content_paid_tier_input_token_count"
)
_MODEL = "gemini-3.5-flash-lite"
_VIOLATION = {
    "quotaMetric": _QUOTA_METRIC,
    "quotaId": _QUOTA_ID,
    "quotaDimensions": {"model": _MODEL, "location": "global"},
    "quotaValue": "4000000",
}
_QUOTA = {
    "@type": "type.googleapis.com/google.rpc.QuotaFailure",
    "violations": [_VIOLATION],
}
_RETRY = {
    "@type": "type.googleapis.com/google.rpc.RetryInfo",
    "retryDelay": "37s",
}
_HELP = {
    "@type": "type.googleapis.com/google.rpc.Help",
    "links": [
        {"description": _MARKER, "url": f"https://example.invalid/{_MARKER}"}
    ],
}
_QUOTA_TEXT = f"quotaId={_QUOTA_ID} quotaMetric={_QUOTA_METRIC} model={_MODEL}"
_NOW_429 = "Gemini 429 RESOURCE_EXHAUSTED after 2 attempts: ClientError 429"


def _quota_error(details=None, *, cls=genai_errors.ClientError, code=429):
    """SDK 가 만드는 모양: details 속성 = 응답 JSON 전체."""
    error = {"code": code, "message": _MARKER, "status": _MARKER}
    if details is not None:
        error["details"] = details
    return cls(code, {"error": error}, MagicMock())


def _violations(*violations):
    return [{"violations": list(violations)}]


@pytest.mark.parametrize(
    "details, text",
    [
        ([_QUOTA, _HELP, _RETRY], f"{_QUOTA_TEXT} retryDelay=37s"),
        ([_QUOTA], _QUOTA_TEXT),
        ([_RETRY], "retryDelay=37s"),
        ([{"retryDelay": "0.5s"}], "retryDelay=0.5s"),
        # model 은 quotaDimensions 에서만, 있을 때만
        (_violations({"quotaId": "A-1"}), "quotaId=A-1"),
        (
            _violations(
                {"quotaDimensions": {"model": "m-1", "location": "global"}}
            ),
            "model=m-1",
        ),
        # 위반이 여럿이면 쉼표로 잇고, 앞의 3개까지만
        (
            _violations(*({"quotaId": f"Q{i}"} for i in range(1, 6))),
            "quotaId=Q1,Q2,Q3",
        ),
        # 값은 응답 순서로 앞의 위반 3개에서만 고른다
        (
            [
                {
                    "violations": [
                        {"quotaId": "Q1"},
                        *(
                            {
                                "quotaId": f"Q{i}",
                                "quotaDimensions": {"model": f"m{i}"},
                            }
                            for i in range(2, 6)
                        ),
                    ]
                },
                _RETRY,
            ],
            "quotaId=Q1,Q2,Q3 model=m2,m3 retryDelay=37s",
        ),
        (
            _violations(
                {"quotaId": "Q1"}, {"quotaId": "Q2"}, "x", {"quotaId": "Q4"}
            ),
            "quotaId=Q1,Q2",
        ),
        # 맞지 않는 값은 그 값만 버린다
        (
            [{"violations": "x"}, _RETRY],
            "retryDelay=37s",
        ),
        (
            _violations(
                {"quotaId": "ok", "quotaMetric": f"a\nERROR {_MARKER}"},
            ),
            "quotaId=ok",
        ),
        # 실을 값이 없는 모양들
        (None, ""),
        ([], ""),
        ({"@type": "x", "violations": [_VIOLATION]}, ""),
        (["x", 3, None], ""),
        (_violations("x", 3, None), ""),
        (_violations({"quotaId": 7, "quotaMetric": {"a": 1}}), ""),
        (_violations({"quotaId": "has space"}), ""),
        (_violations({"quotaId": "a=b"}), ""),
        (_violations({"quotaId": "x" * 201}), ""),
        (_violations({"quotaId": ""}), ""),
        (_violations({"quotaDimensions": "gemini"}), ""),
        (_violations({"quotaDimensions": {"model": 3}}), ""),
        ([{"retryDelay": {"seconds": 37}}], ""),
        ([{"retryDelay": "37"}], ""),
        ([{"retryDelay": "37s\n"}], ""),
        ([{"retryDelay": f"37s {_MARKER}"}], ""),
    ],
)
def test_quota_log_text_picks_whitelisted_fields_only(details, text):
    """429 본문에서 한도 이름·모델·권장 대기만 고른다 (#497)."""
    assert quota_log_text(_quota_error(details)) == text


def test_quota_log_text_reads_the_error_the_sdk_builds_from_a_response():
    """SDK 가 응답에서 만든 예외로 확인한다(SDK 를 올릴 때 본문 자리가 바뀌면 걸린다)."""
    body = {
        "error": {"code": 429, "message": _MARKER, "details": [_QUOTA, _RETRY]}
    }

    with pytest.raises(genai_errors.ClientError) as excinfo:
        genai_errors.APIError.raise_for_response(httpx.Response(429, json=body))

    assert quota_log_text(excinfo.value) == f"{_QUOTA_TEXT} retryDelay=37s"


def test_quota_log_text_is_empty_for_other_errors_and_never_raises():
    full = [_QUOTA, _RETRY]
    assert quota_log_text(_quota_error(full, code=400)) == ""
    assert (
        quota_log_text(
            _quota_error(full, cls=genai_errors.ServerError, code=503)
        )
        == ""
    )
    assert quota_log_text(ValueError("x")) == ""
    assert quota_log_text(GeminiQuotaExhausted("ClientError 429")) == ""
    # 본문이 JSON 이 아니면 SDK 가 error 키 없는 dict 를 대신 만든다
    not_json = genai_errors.ClientError(
        429, {"message": _MARKER, "status": "Too Many Requests"}, MagicMock()
    )
    assert quota_log_text(not_json) == ""
    exc = _quota_error(full)
    for broken in (None, [1], "x", {"error": "x"}, {"error": {"details": 3}}):
        exc.details = broken
        assert quota_log_text(exc) == ""


def _exhaust(make, caplog):
    """2번 모두 실패시키고 (올라온 예외, 공용 데코레이터의 로그 레코드들)."""

    @retry_on_resource_exhausted(max_attempts=2, initial_wait=0.0)
    def always_fails():
        raise make()

    with caplog.at_level("DEBUG"):
        with pytest.raises(Exception) as excinfo:
            always_fails()
        # 호출부의 exc_info=True 로거가 그리는 traceback 에도 원문이 없어야 한다
        logging.getLogger("caller").error("failed", exc_info=excinfo.value)
    records = [r for r in caplog.records if r.name == "app.utils.gemini_retry"]
    return excinfo.value, records


def test_exhausted_429_log_appends_quota_fields(caplog):
    """소진 줄 뒤에 한도 이름·모델·권장 대기가 붙고, 올라가는 예외는 그대로다 (#497)."""
    sdk_error = _quota_error([_QUOTA, _HELP, _RETRY])

    exc, (record,) = _exhaust(lambda: sdk_error, caplog)

    assert record.levelname == "ERROR"
    assert record.getMessage() == f"{_NOW_429} {_QUOTA_TEXT} retryDelay=37s"
    assert _MARKER not in caplog.text
    # 응답·저장값으로 가는 글은 바뀌지 않는다
    assert isinstance(exc, GeminiQuotaExhausted)
    assert str(exc) == "ClientError 429"
    assert exc.__cause__ is None
    assert exc.__suppress_context__ is True
    assert safe_error_text(sdk_error) == "ClientError 429"
    assert safe_error_text(exc) == "ClientError 429"


@pytest.mark.parametrize(
    "details",
    [
        None,
        {"@type": "x"},
        ["x", 3, None],
        [{"violations": "x"}],
        _violations({"quotaId": 7, "quotaMetric": f"a\nERROR {_MARKER}"}),
        [{"retryDelay": {"seconds": 37}}],
    ],
)
def test_exhausted_429_log_is_unchanged_without_usable_fields(caplog, details):
    exc, (record,) = _exhaust(lambda: _quota_error(details), caplog)

    assert isinstance(exc, GeminiQuotaExhausted)
    assert (record.levelname, record.getMessage()) == ("ERROR", _NOW_429)
    assert _MARKER not in caplog.text


def test_exhausted_503_log_ignores_quota_fields(caplog):
    exc, (record,) = _exhaust(
        lambda: _quota_error(
            [_QUOTA, _RETRY], cls=genai_errors.ServerError, code=503
        ),
        caplog,
    )

    assert isinstance(exc, GeminiServerOverloaded)
    assert record.getMessage() == (
        "Gemini 5xx server overload after 2 attempts: ServerError 503"
    )


def test_recovered_429_logs_nothing(caplog):
    errors = [_quota_error([_QUOTA, _RETRY])]

    @retry_on_resource_exhausted(max_attempts=2, initial_wait=0.0)
    def flaky():
        if errors:
            raise errors.pop()
        return "ok"

    with caplog.at_level("DEBUG"):
        assert flaky() == "ok"

    assert [
        r for r in caplog.records if r.name == "app.utils.gemini_retry"
    ] == []
