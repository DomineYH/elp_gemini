"""#494 PR 2: 처리되지 않은 예외와 DB 오류의 로그에 SDK·전송 원문과 바인딩 값이 남지 않는다."""

import io
import logging
import traceback

import httpx
import pytest
from fastapi.testclient import TestClient
from google.genai import errors as genai_errors
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.config import settings
from app.db import engine
from app.main import app
from app.middleware import AuthMiddleware
from app.utils.logging import RawTextTracebackFilter, setup_logging

MARK = "sensitive-marker-494"
_SDK_BODY = {
    "error": {"code": 403, "message": MARK, "status": "PERMISSION_DENIED"}
}
RAISES = {
    "sdk": lambda: genai_errors.ClientError(403, _SDK_BODY),
    "transport": lambda: httpx.ConnectError(MARK),
    "app": lambda: RuntimeError("x"),
}
RAW = [("sdk", "ClientError 403"), ("transport", "ConnectError")]
PREFIXES = ["/api/__test_494/", "/__test_494/"]


@pytest.fixture
def boom_routes(monkeypatch):
    """예외를 처리 없이 올리는 임시 공개 라우트 (API, HTML)"""

    async def boom(kind: str):
        raise RAISES[kind]()

    for prefix in PREFIXES:
        app.add_api_route(prefix + "{kind}", boom)
    monkeypatch.setattr(
        AuthMiddleware,
        "WHITELIST_PREFIXES",
        AuthMiddleware.WHITELIST_PREFIXES + PREFIXES,
    )
    yield
    del app.router.routes[-len(PREFIXES) :]


def _get(path, caplog):
    client = TestClient(app, raise_server_exceptions=False)
    response = client.get(path, headers={"accept": "text/html"})
    assert response.status_code == 500
    assert "내부 서버 오류가 발생했습니다." in response.text
    assert MARK not in response.text
    [record] = [r for r in caplog.records if r.name == "app.main"]
    return record.getMessage()


@pytest.mark.parametrize("prefix", PREFIXES)
@pytest.mark.parametrize(("kind", "shown"), RAW)
def test_unhandled_raw_text_error_logs_kind_and_path_only(
    boom_routes, caplog, prefix, kind, shown
):
    message = _get(prefix + kind, caplog)

    assert message == f"처리되지 않은 예외: {shown} - Path: {prefix}{kind}"
    assert MARK not in caplog.text
    assert "Traceback" not in caplog.text


def test_unhandled_app_error_keeps_text_and_traceback(boom_routes, caplog):
    message = _get("/api/__test_494/app", caplog)

    assert message == "처리되지 않은 예외: x - Path: /api/__test_494/app"
    assert "Traceback" in caplog.text and "RuntimeError: x" in caplog.text


async def test_app_engine_db_error_hides_bound_values():
    with pytest.raises(OperationalError) as info:
        async with engine.connect() as conn:
            await conn.execute(
                text("select :v from no_such_table_494"), {"v": MARK}
            )

    shown = "".join(traceback.format_exception(info.value))
    assert MARK not in shown
    # SQL 문장은 남는다
    assert "no_such_table_494" in str(info.value)


def _uvicorn_log(exc: BaseException) -> str:
    """uvicorn 이 찍는 모양 그대로 찍고(h11_impl.py·httptools_impl.py 의 run_asgi) 처리기에 나온 글을 돌려준다."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    logger = logging.getLogger("uvicorn.error")
    logger.addHandler(handler)
    try:
        logger.error("Exception in ASGI application\n", exc_info=exc)
    finally:
        logger.removeHandler(handler)
    return stream.getvalue()


def _raised(exc: BaseException) -> BaseException:
    try:
        raise exc
    except type(exc) as caught:
        return caught


@pytest.mark.parametrize(("kind", "shown"), RAW)
def test_uvicorn_error_record_with_raw_text_error_has_kind_only(kind, shown):
    out = _uvicorn_log(_raised(RAISES[kind]()))

    assert out == f"Exception in ASGI application: {shown}\n"


def test_uvicorn_error_record_with_app_error_keeps_traceback():
    out = _uvicorn_log(_raised(RAISES["app"]()))

    assert out.startswith("Exception in ASGI application\n")
    assert "Traceback" in out and "RuntimeError: x" in out


def test_setup_logging_twice_attaches_one_filter():
    # python -m app.main 은 app.main 을 두 번 실행한다(__main__, app.main)
    setup_logging(debug=settings.DEBUG)

    filters = logging.getLogger("uvicorn.error").filters
    assert [type(f) for f in filters].count(RawTextTracebackFilter) == 1
