"""Tests verifying which File Search store QnA searches.

The QnA service searches the store named in the latest upload row
(``fs_store_id``). It never looks a user store up by display name (#470;
before that the store was resolved as ``user-{user_id}-store``, #91 §0).

These tests exercise the real ``ask_question`` code path.
"""

from collections import Counter
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.db import Base, get_db
from app.dependencies import get_current_user
from app.models.chat_messages import ChatMessage, MessageRole
from app.models.chat_sessions import ChatSession
from app.models.lessonplan_uploads import LessonPlanUpload
from app.models.users import User
from app.routers import qna

ROW_STORE = "fileSearchStores/row42"


def _mock_db():
    """Build a mock AsyncSession: valid session, indexed upload, empty history."""
    db = AsyncMock()
    mock_session = Mock()
    session_result = Mock()
    session_result.scalar_one_or_none.return_value = mock_session
    # 색인된 최신 업로드 (#468)
    upload_result = Mock()
    upload_result.scalar_one_or_none.return_value = Mock(
        fs_document_id="documents/d", fs_store_id=ROW_STORE
    )
    history_result = Mock()
    history_result.scalars.return_value.all.return_value = []
    db.execute = AsyncMock(
        side_effect=[session_result, upload_result, history_result]
    )
    return db


def _make_service(db):
    """Create a QnAService with mocked Gemini client and prompt."""
    with patch("app.services.qna_service.genai.Client"):
        from app.services.qna_service import QnAService

        svc = QnAService(db=db)
    svc.prompt_loader.get_prompt = Mock(return_value="QnA system prompt")
    mock_resp = Mock()
    mock_resp.text = "answer"
    mock_resp.candidates = []
    svc.client.models.generate_content = Mock(return_value=mock_resp)
    return svc


# Patches for modules imported inside ask_question's body.
# These are scoped to the source modules so the in-function
# ``from X import Y`` picks up the mock.
_COMMON_PATCHES = [
    # criteria_context_service — sync state ok, no notice
    "app.services.criteria_context_service.criteria_sync_notice",
    "app.repositories.app_state_repository.AppStateRepository",
    # question_analyzer
    "app.services.question_analyzer.QuestionAnalyzer",
]


class TestQnAStoreUserIdKeying:
    """Verify QnA searches the upload row's store via ask_question."""

    @pytest.mark.asyncio
    async def test_general_question_searches_the_upload_row_store(self):
        """
        Full ask_question path for a general question:
        the only File Search tool must name the row's ``fs_store_id``.
        """
        with patch.object(settings, "GOOGLE_API_KEY", "test-key"):
            db = _mock_db()
            svc = _make_service(db)

            svc.file_search_service.store_exists = Mock(return_value=True)

            with (
                patch(_COMMON_PATCHES[0], AsyncMock(return_value=None)),
                patch(_COMMON_PATCHES[1], Mock()),
                patch(_COMMON_PATCHES[2]) as MockQA,  # noqa: N806
            ):
                MockQA.return_value.analyze_question.return_value = {
                    "question_type": "general",
                    "metadata_filter": None,
                }

                result = await svc.ask_question(
                    session_id=1,
                    question="What is in my document?",
                    user_id=42,
                    username="testuser",
                )

            # THE critical assertion: 업로드 행의 fs_store_id 로 검색한다 (#470)
            call = svc.client.models.generate_content.call_args
            assert _store_names(call.kwargs["config"]) == [[ROW_STORE]]
            svc.file_search_service.store_exists.assert_called_once_with(
                ROW_STORE
            )
            # Sanity
            assert result["answer"] == "answer"

    @pytest.mark.asyncio
    async def test_eval_question_searches_the_upload_row_store(self):
        """
        Full ask_question path for an evaluation question:
        pass 1 must search the row's ``fs_store_id``; the rubric store
        comes from ``get_rubric_store_id``.
        """
        with patch.object(settings, "GOOGLE_API_KEY", "test-key"):
            db = _mock_db()
            svc = _make_service(db)

            svc.file_search_service.store_exists = Mock(return_value=True)
            svc.file_search_service.get_rubric_store_id = Mock(
                return_value="fileSearchStores/rubric"
            )

            with (
                patch(_COMMON_PATCHES[0], AsyncMock(return_value=None)),
                patch(_COMMON_PATCHES[1], Mock()),
                patch(_COMMON_PATCHES[2]) as MockQA,  # noqa: N806
                patch(
                    "app.services.criteria_vector_service"
                    ".CriteriaVectorService.active_stable_id_filter",
                    new=AsyncMock(return_value="some_filter"),
                ),
            ):
                MockQA.return_value.analyze_question.return_value = {
                    "question_type": "evaluation",
                    "metadata_filter": None,
                }

                result = await svc.ask_question(
                    session_id=1,
                    question="Evaluate my lesson plan",
                    user_id=42,
                    username="testuser",
                )

            # THE critical assertion: 1패스는 업로드 행의 fs_store_id 로 검색한다 (#470)
            pass1 = svc.client.models.generate_content.call_args_list[0]
            assert _store_names(pass1.kwargs["config"]) == [[ROW_STORE]]
            svc.file_search_service.get_rubric_store_id.assert_called_once_with()
            svc.file_search_service.store_exists.assert_called_once_with(
                ROW_STORE
            )
            # Sanity
            assert result["answer"] == "answer"

    def test_store_name_format_is_user_id_based(self):
        """
        The store name from user_id=42 must be 'user-42-store',
        matching the upload path convention.
        """
        from app.services.file_search_service import _sanitize_display_name

        assert _sanitize_display_name("user-42-store") == "user-42-store"

    def test_store_name_differs_from_username_based(self):
        """
        user-{id}-store != user-{username}-store for the same user,
        proving the re-keying actually changes the store target.
        """
        from app.services.file_search_service import _sanitize_display_name

        id_store = _sanitize_display_name("user-42-store")
        username_store = _sanitize_display_name("user-testuser-store")
        assert id_store != username_store


# --- #468 B: 색인된 최신 업로드가 없으면 QnA 를 거부한다 ---------------------

INDEX_MISSING_DETAIL = (
    "지도안 검색 색인이 없습니다. 지도안을 다시 업로드한 뒤 질문해 주세요."
)


class FakeGenai:
    """genai.Client 대역: 남은 user-{id}-store(문서 1개)와 호출 횟수 (#468)."""

    def __init__(self, user_id, answer="답변"):
        from app.services.lessonplan_analysis_service import (
            _LESSONPLAN_RETRIEVE_QUERY,
        )

        self.calls = Counter()
        self.configs = []
        self.user_store = f"fileSearchStores/u{user_id}"
        stores = [
            SimpleNamespace(
                name=self.user_store, display_name=f"user-{user_id}-store"
            ),
            SimpleNamespace(
                name="fileSearchStores/rubric", display_name="rubric-store"
            ),
        ]
        chunk = SimpleNamespace(
            retrieved_context=SimpleNamespace(
                title="plan.pdf", text="원문", uri=None
            )
        )
        pass1 = SimpleNamespace(
            text="지도안 원문",
            candidates=[
                SimpleNamespace(
                    grounding_metadata=SimpleNamespace(
                        grounding_chunks=[chunk]
                    ),
                    finish_reason=None,
                )
            ],
        )

        def count(name, value):
            def call(*args, **kwargs):
                self.calls[name] += 1
                return value(**kwargs) if callable(value) else value

            return call

        def generate(*, model, contents, config):
            self.configs.append(config)
            if contents == _LESSONPLAN_RETRIEVE_QUERY:
                return pass1
            return SimpleNamespace(
                text=answer,
                candidates=[],
                usage_metadata=SimpleNamespace(
                    tool_use_prompt_token_count=9499
                ),
            )

        self.models = SimpleNamespace(
            generate_content=count("generate", generate)
        )
        self.file_search_stores = SimpleNamespace(
            list=count("stores.list", stores),
            get=count("stores.get", SimpleNamespace(name=self.user_store)),
            create=count(
                "stores.create",
                SimpleNamespace(
                    name="fileSearchStores/new", display_name="new"
                ),
            ),
            documents=SimpleNamespace(
                list=count(
                    "documents.list", [SimpleNamespace(name="documents/old")]
                )
            ),
        )


@pytest_asyncio.fixture
async def qna_db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/qna.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        users = [
            User(username=name, nickname=name, hashed_password="x")
            for name in ("newcomer", "other")
        ]
        db.add_all(users)
        await db.commit()
    yield factory, users[0], users[1]
    await engine.dispose()


@pytest_asyncio.fixture
async def qna_post(qna_db, monkeypatch):
    """가짜 SDK 로 실제 QnA 라우트·서비스를 부른다. (응답, fake)."""
    from app.services.file_search_service import FileSearchService

    factory, user, _ = qna_db
    test_app = FastAPI()
    test_app.include_router(qna.router)

    async def override_get_db():
        async with factory() as db:
            yield db

    test_app.dependency_overrides[get_db] = override_get_db
    test_app.dependency_overrides[get_current_user] = lambda: user

    async def _post(path, question="지도안의 학습 목표는?"):
        fake = FakeGenai(user.id)
        monkeypatch.setattr(FileSearchService, "_client", fake)
        with (
            patch("app.services.qna_service.genai.Client", return_value=fake),
            patch(
                "app.services.prompt_loader_service.PromptLoaderService.get_prompt",
                return_value="QnA system prompt",
            ),
            patch(
                "app.services.criteria_context_service.criteria_sync_notice",
                AsyncMock(return_value=None),
            ),
            patch(
                "app.services.criteria_vector_service"
                ".CriteriaVectorService.active_stable_id_filter",
                new=AsyncMock(return_value='stable_id="A"'),
            ),
        ):
            async with AsyncClient(
                transport=ASGITransport(app=test_app),
                base_url="http://testserver",
            ) as client:
                response = await client.post(path, json={"question": question})
        return response, fake

    return _post


async def _qna_rows(factory, model):
    async with factory() as db:
        return (
            (await db.execute(select(model).order_by(model.id))).scalars().all()
        )


def _assert_rejected(response, fake, caplog):
    assert response.status_code == 404, response.text
    assert response.json() == {"detail": INDEX_MISSING_DETAIL}
    assert fake.calls == {}
    # 색인 없음은 정상 거부다. 라우터 WARNING 한 줄만 남고
    # ERROR 와 트레이스백은 없다 (#488)
    records = [
        r
        for r in caplog.records
        if r.name in ("app.routers.qna", "app.services.qna_service")
        and r.levelname in ("WARNING", "ERROR", "CRITICAL")
    ]
    assert [(r.name, r.levelname, bool(r.exc_info)) for r in records] == [
        ("app.routers.qna", "WARNING", False)
    ]


OWNED_DOC = "documents/x"


@pytest.fixture
def asked():
    """ask_question 까지 간 횟수. 라우터의 색인 검사에서 끝나면 0 이다.

    두 검사의 응답이 같아서, 세션을 찾아 서비스까지 갔는지는 이것으로만 보인다.
    """
    from app.services.qna_service import QnAService

    with patch.object(
        QnAService,
        "ask_question",
        autospec=True,
        side_effect=QnAService.ask_question,
    ) as spy:
        yield spy


async def _seed_owned_session(factory, user):
    async with factory() as db:
        chat = ChatSession(
            user_id=user.id,
            title="old",
            user_type="미지정",
            document_id=OWNED_DOC,
        )
        db.add(chat)
        await db.flush()
        db.add_all(
            [
                ChatMessage(
                    session_id=chat.id, role=MessageRole.USER, content="q0"
                ),
                ChatMessage(
                    session_id=chat.id, role=MessageRole.ASSISTANT, content="a0"
                ),
            ]
        )
        await db.commit()
        return chat.id


async def _snapshot(factory):
    sessions = await _qna_rows(factory, ChatSession)
    messages = await _qna_rows(factory, ChatMessage)
    return [s.id for s in sessions], [
        (m.session_id, m.content) for m in messages
    ]


@pytest.mark.asyncio
async def test_document_ask_rejects_missing_upload(qna_db, qna_post, caplog):
    factory, _, _ = qna_db

    response, fake = await qna_post("/api/qna/no-such-document")

    _assert_rejected(response, fake, caplog)
    assert await _snapshot(factory) == ([], [])


@pytest.mark.asyncio
async def test_owned_session_ask_rejects_missing_upload(
    qna_db, qna_post, caplog, asked
):
    factory, user, _ = qna_db
    await _seed_owned_session(factory, user)
    before = await _snapshot(factory)

    response, fake = await qna_post(f"/api/qna/{OWNED_DOC}")

    _assert_rejected(response, fake, caplog)
    assert asked.await_count == 1
    assert await _snapshot(factory) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("document_id", [None, ""], ids=["None", "빈 문자열"])
@pytest.mark.parametrize("route", ["document", "session"])
async def test_qna_rejects_latest_unindexed_upload(
    qna_db, qna_post, caplog, asked, document_id, route
):
    factory, user, other = qna_db
    same_time = datetime(2026, 11, 26, 9, 0, 0)
    async with factory() as db:
        db.add_all(
            [
                # 과거 색인 행과 다른 사용자의 유효 행은 판정에 쓰지 않는다
                LessonPlanUpload(
                    user_id=user.id,
                    filename="old.pdf",
                    original_filename="old.pdf",
                    fs_document_id="documents/old",
                    created_at=datetime(2026, 11, 1),
                ),
                LessonPlanUpload(
                    user_id=user.id,
                    filename="tie_indexed.pdf",
                    original_filename="tie_indexed.pdf",
                    fs_document_id="documents/tie",
                    created_at=same_time,
                ),
                LessonPlanUpload(
                    user_id=user.id,
                    filename="latest.pdf",
                    original_filename="latest.pdf",
                    fs_document_id=document_id,
                    created_at=same_time,
                ),
                LessonPlanUpload(
                    user_id=other.id,
                    filename="other.pdf",
                    original_filename="other.pdf",
                    fs_document_id="documents/other",
                    created_at=datetime(2026, 11, 27),
                ),
            ]
        )
        await db.commit()
    if route == "session":
        await _seed_owned_session(factory, user)
    before = await _snapshot(factory)
    uploads_before = len(await _qna_rows(factory, LessonPlanUpload))

    response, fake = await qna_post(f"/api/qna/{OWNED_DOC}")

    _assert_rejected(response, fake, caplog)
    # 세션이 있으면 서비스의 검사에서, 없으면 라우터의 검사에서 거부된다
    assert asked.await_count == (1 if route == "session" else 0)
    assert await _snapshot(factory) == before
    assert len(await _qna_rows(factory, LessonPlanUpload)) == uploads_before


async def _seed_indexed_upload(factory, user, original="plan.pdf"):
    async with factory() as db:
        upload = LessonPlanUpload(
            user_id=user.id,
            filename="newcomer_plan.pdf",
            original_filename=original,
            fs_document_id="documents/new",
            fs_store_id=f"fileSearchStores/u{user.id}",
        )
        db.add(upload)
        await db.commit()
        return upload.id


def _store_names(config):
    return [tool.file_search.file_search_store_names for tool in config.tools]


@pytest.mark.asyncio
async def test_indexed_upload_keeps_qna_search(qna_db, qna_post):
    factory, user, _ = qna_db
    upload_id = await _seed_indexed_upload(factory, user)

    # 일반 질문: 자기 스토어 도구 하나 (다른 문서 키로도 같은 스토어)
    response, fake = await qna_post("/api/qna/someone-elses-document")
    assert response.status_code == 200, response.text
    assert response.json()["answer"] == "답변"
    assert fake.calls["generate"] == 1
    assert fake.calls["stores.create"] == 0
    assert [_store_names(c) for c in fake.configs] == [[[fake.user_store]]]
    (chat,) = await _qna_rows(factory, ChatSession)
    assert (chat.upload_id, chat.title) == (upload_id, "plan.pdf")
    assert chat.document_id == "someone-elses-document"

    # 같은 세션의 둘째 질문(평가): 1패스 사용자 스토어, 2패스 활성 필터 rubric
    response, fake = await qna_post(
        "/api/qna/someone-elses-document", question="이 수업을 평가해줘"
    )
    assert response.status_code == 200, response.text
    assert response.json()["session_id"] == chat.id
    pass1, final = fake.configs
    assert _store_names(pass1) == [[fake.user_store]]
    assert [
        (t.file_search.file_search_store_names, t.file_search.metadata_filter)
        for t in final.tools
    ] == [(["fileSearchStores/rubric"], 'stable_id="A"')]
    assert len(await _qna_rows(factory, ChatMessage)) == 4


@pytest.mark.asyncio
async def test_index_lost_after_session_created_drops_empty_session(
    qna_db, qna_post, caplog
):
    from app.services import qna_service

    factory, user, _ = qna_db
    await _seed_indexed_upload(factory, user)
    real = qna_service.require_indexed_upload
    checks = []

    async def lost_after_first(db, user_id):
        # 라우터 검사 뒤 서비스 검사 전에 색인이 비워진 경우
        checks.append(user_id)
        if len(checks) == 1:
            return await real(db, user_id)
        raise qna_service.QnAIndexMissing(INDEX_MISSING_DETAIL)

    with patch.object(qna_service, "require_indexed_upload", lost_after_first):
        response, fake = await qna_post("/api/qna/documents/x")

    _assert_rejected(response, fake, caplog)
    assert len(checks) == 2
    assert await _snapshot(factory) == ([], [])
