"""Gemini 타임아웃은 504로 알리고 빈 자동 세션을 남기지 않는다 (#218)"""

import logging
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.db import Base, get_db
from app.dependencies import get_current_user
from app.models.chat_messages import ChatMessage, MessageRole
from app.models.chat_sessions import ChatSession
from app.models.lessonplan_uploads import LessonPlanUpload
from app.models.users import User
from app.routers import qna
from app.services.simulation.errors import CODES
from app.utils.gemini_retry import GeminiQuotaExhausted, GeminiServerOverloaded
from tests.test_qna_session_title import (
    DOC,
    SessionLocal,
    engine,
    override_get_db,
)

DETAIL = "AI 응답이 지연되고 있습니다. 잠시 후 다시 시도해 주세요."


@pytest_asyncio.fixture
async def user():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    async with SessionLocal() as db:
        row = User(
            username="timeout_user",
            nickname="Timeout User",
            hashed_password="hashed",
            is_admin=False,
        )
        db.add(row)
        await db.commit()
        # 색인된 업로드가 있어야 질문할 수 있다 (#468)
        db.add(
            LessonPlanUpload(
                user_id=row.id,
                filename="plan.pdf",
                original_filename="plan.pdf",
                fs_document_id="documents/d",
                fs_store_id="fileSearchStores/d",
            )
        )
        await db.commit()
    yield row
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest_asyncio.fixture
async def client(user):
    test_app = FastAPI()
    test_app.include_router(qna.router)
    test_app.dependency_overrides[get_db] = override_get_db
    test_app.dependency_overrides[get_current_user] = lambda: user
    with patch(
        "app.services.qna_service.QnAService.ask_question",
        AsyncMock(side_effect=httpx.ReadTimeout("timed out")),
    ):
        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as async_client:
            yield async_client


async def _sessions():
    async with SessionLocal() as db:
        return (await db.execute(select(ChatSession))).scalars().all()


def _router_errors(caplog):
    return [
        r
        for r in caplog.records
        if r.name == "app.routers.qna" and r.levelname == "ERROR"
    ]


async def _existing_session(user):
    async with SessionLocal() as db:
        row = ChatSession(user_id=user.id, title="lesson.pdf", document_id=DOC)
        db.add(row)
        await db.commit()
        return row.id


@pytest.mark.asyncio
async def test_first_question_timeout_returns_504_and_no_session(
    client, caplog
):
    response = await client.post(f"/api/qna/{DOC}", json={"question": "질문"})

    assert response.status_code == 504, response.text
    assert response.json()["detail"] == DETAIL
    assert await _sessions() == []
    # 종류가 알려진 시간 초과는 트레이스백 없이 종류만 남긴다 (#488)
    (record,) = _router_errors(caplog)
    assert not record.exc_info
    assert record.getMessage() == "문서 대화 처리 실패: ReadTimeout"


@pytest.mark.asyncio
async def test_timeout_in_existing_session_keeps_session(client, user):
    session_id = await _existing_session(user)

    response = await client.post(f"/api/qna/{DOC}", json={"question": "질문"})

    assert response.status_code == 504, response.text
    assert response.json()["detail"] == DETAIL
    assert [s.id for s in await _sessions()] == [session_id]


@pytest.mark.asyncio
async def test_session_ask_timeout_returns_504(client, user):
    session_id = await _existing_session(user)

    response = await client.post(
        f"/api/qna/sessions/{session_id}/ask", json={"question": "질문"}
    )

    assert response.status_code == 504, response.text
    assert response.json()["detail"] == DETAIL
    assert [s.id for s in await _sessions()] == [session_id]


@pytest.mark.asyncio
async def test_first_question_error_hides_internal_detail(client, caplog):
    error = RuntimeError("fileSearchStores/user3store-abc/documents/x")
    with patch(
        "app.services.qna_service.QnAService.ask_question",
        AsyncMock(side_effect=error),
    ):
        response = await client.post(
            f"/api/qna/{DOC}", json={"question": "질문"}
        )

    assert response.status_code == 500, response.text
    assert "fileSearchStores" not in response.json()["detail"]
    assert await _sessions() == []
    # 원인을 모르는 오류는 트레이스백을 남기고, 메시지에는 종류만 쓴다 (#488)
    (record,) = _router_errors(caplog)
    assert record.exc_info
    assert record.getMessage() == "문서 대화 처리 실패: RuntimeError"


# --- 재시도가 끝난 429·503 은 같은 상태와 Retry-After 로 안내한다 (#496) ------

BUSY = [
    (GeminiQuotaExhausted, "RESOURCE_EXHAUSTED"),
    (GeminiServerOverloaded, "MODEL_OVERLOADED"),
]


async def _post(client, user, route, error):
    """route 가 "ask" 면 앞선 대화가 있는 세션에, "doc" 이면 첫 질문으로 묻는다."""
    path, session_id = f"/api/qna/{DOC}", None
    if route == "ask":
        session_id = await _existing_session(user)
        async with SessionLocal() as db:
            db.add(
                ChatMessage(
                    session_id=session_id,
                    role=MessageRole.USER,
                    content="앞선 질문",
                )
            )
            await db.commit()
        path = f"/api/qna/sessions/{session_id}/ask"
    with patch(
        "app.services.qna_service.QnAService.ask_question",
        AsyncMock(side_effect=error),
    ):
        response = await client.post(path, json={"question": "질문"})
    return response, session_id


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["doc", "ask"])
@pytest.mark.parametrize("error, code", BUSY, ids=["429", "503"])
async def test_exhausted_gemini_error_tells_user_to_retry_later(
    client, user, caplog, route, error, code
):
    response, session_id = await _post(client, user, route, error("소진"))

    status, message = CODES[code]
    assert response.status_code == status, response.text
    assert response.headers["retry-after"] == "30"
    # 화면은 detail 이 문자열일 때만 그대로 보여 준다 (dashboard.html)
    assert response.json() == {"detail": message}
    # 첫 질문이면 빈 세션을 지우고, 기존 세션이면 앞선 대화까지 그대로 둔다
    assert [s.id for s in await _sessions()] == (
        [session_id] if session_id else []
    )
    async with SessionLocal() as db:
        messages = (await db.execute(select(ChatMessage))).scalars().all()
    assert len(messages) == (1 if session_id else 0)
    # 라우터 로그는 WARNING 한 줄, 종류 이름만, 트레이스백 없음
    (record,) = [
        r
        for r in caplog.records
        if r.name == "app.routers.qna" and r.levelno >= logging.WARNING
    ]
    assert record.levelname == "WARNING"
    assert not record.exc_info
    prefix = "QnA 질문 처리" if route == "ask" else "문서 대화"
    assert record.getMessage() == f"{prefix} 일시 실패: {error.__name__}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "route, detail",
    [
        ("doc", "대화 처리 중 오류가 발생했습니다."),
        ("ask", "질문 처리 중 오류가 발생했습니다."),
    ],
)
async def test_other_errors_stay_500_without_retry_after(
    client, user, route, detail
):
    response, _ = await _post(client, user, route, RuntimeError("boom"))

    assert response.status_code == 500, response.text
    assert response.json() == {"detail": detail}
    assert "retry-after" not in response.headers


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["doc", "ask"])
async def test_timeout_has_no_retry_after(client, user, route):
    response, _ = await _post(
        client, user, route, httpx.ReadTimeout("timed out")
    )

    assert response.status_code == 504, response.text
    assert "retry-after" not in response.headers
