"""QnA·평가·File Search의 generate_content만 일시 오류에 다시 부른다 (#372)"""

import time
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from google.genai import errors as genai_errors
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.db import Base, get_db
from app.dependencies import get_current_user
from app.models.chat_messages import ChatMessage
from app.models.chat_sessions import ChatSession
from app.models.lessonplan_uploads import LessonPlanUpload
from app.models.users import User
from app.routers import evaluations, qna
from app.services.criteria_vector_service import CriteriaVectorService
from app.services.eval_service import EvaluationService
from app.services.file_search_service import FileSearchService
from app.services.lessonplan_analysis_service import (
    _LESSONPLAN_RETRIEVE_QUERY,
)
from app.services.simulation.errors import CODES
from tests.test_qna_session_title import (
    DOC,
    SessionLocal,
    engine,
    override_get_db,
)


def _api_error(cls, code):
    return cls(code, {"error": {"code": code, "message": "x"}}, MagicMock())


def _429():
    return _api_error(genai_errors.ClientError, 429)


def _503():
    return _api_error(genai_errors.ServerError, 503)


def _dropped():
    return httpx.RemoteProtocolError("Server disconnected")


TRANSIENT = [_429, _503, _dropped]
NOT_RETRIED = [
    lambda: httpx.ReadTimeout("timed out"),
    lambda: _api_error(genai_errors.ClientError, 400),
    lambda: _api_error(genai_errors.ClientError, 403),
]


class FakeModels:
    """단계마다 넣어 둔 오류를 차례로 던지고, 그 뒤엔 응답을 준다."""

    def __init__(self, stage_of, errors):
        self.stage_of = stage_of
        self.errors = {k: list(v) for k, v in errors.items()}
        self.calls = Counter()
        self.configs = {}

    def generate_content(self, *, model, contents, config):
        stage = self.stage_of(contents, config)
        self.calls[stage] += 1
        self.configs[stage] = config
        if self.errors.get(stage):
            raise self.errors[stage].pop(0)
        return SimpleNamespace(text=f"{stage} 답변", candidates=[])


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)


@pytest.fixture(autouse=True)
def restore_shared_client(monkeypatch):
    # genai.Client 패치 중에 만들어진 가짜가 싱글턴에 남아 다른 테스트로 새지 않게 한다
    monkeypatch.setattr(FileSearchService, "_client", FileSearchService._client)


# --- QnA: 문서 대화 경로 (1패스 지도안 조회 + 최종 답변) ---------------------


def _qna_stage(contents, config):
    return "pass1" if contents == _LESSONPLAN_RETRIEVE_QUERY else "final"


@pytest_asyncio.fixture
async def user():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    async with SessionLocal() as db:
        row = User(
            username="retry_user",
            nickname="Retry User",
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
async def ask(user):
    """errors를 넣은 가짜 SDK로 평가성 질문을 한 번 하고 (응답, models, store)."""
    test_app = FastAPI()
    test_app.include_router(qna.router)
    test_app.dependency_overrides[get_db] = override_get_db
    test_app.dependency_overrides[get_current_user] = lambda: user

    async def _ask(**errors):
        models = FakeModels(_qna_stage, errors)
        with (
            patch(
                "app.services.qna_service.genai.Client",
                return_value=SimpleNamespace(models=models),
            ),
            patch("app.services.qna_service.FileSearchService") as fs_cls,
            patch("app.services.qna_service.PromptLoaderService") as pl_cls,
            patch(
                "app.services.criteria_context_service."
                "build_criteria_context_or_notice",
                AsyncMock(return_value=(None, None)),
            ),
            patch.object(
                CriteriaVectorService,
                "active_stable_id_filter",
                AsyncMock(return_value='stable_id="A"'),
            ),
        ):
            store = fs_cls.return_value
            store.get_rubric_store_id = Mock(return_value="fileSearchStores/r")
            pl_cls.return_value.get_prompt = Mock(return_value="system")
            async with AsyncClient(
                transport=ASGITransport(app=test_app),
                base_url="http://testserver",
            ) as client:
                response = await client.post(
                    f"/api/qna/{DOC}", json={"question": "이 수업을 평가해줘"}
                )
        return response, models, store

    return _ask


async def _rows(model):
    async with SessionLocal() as db:
        return (await db.execute(select(model))).scalars().all()


@pytest.mark.asyncio
async def test_qna_first_responses_call_each_stage_once(ask):
    response, models, _ = await ask()

    assert response.status_code == 200, response.text
    assert models.calls == {"pass1": 1, "final": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["pass1", "final"])
@pytest.mark.parametrize("error", TRANSIENT)
async def test_qna_transient_error_once_is_retried(ask, stage, error):
    response, models, store = await ask(**{stage: [error()]})

    assert response.status_code == 200, response.text
    assert response.json()["answer"] == "final 답변"
    other = "final" if stage == "pass1" else "pass1"
    assert models.calls == {stage: 2, other: 1}
    # 재시도는 앞선 스토어 조회·세션 생성을 다시 하지 않는다
    store.store_exists.assert_called_once()
    store.get_rubric_store_id.assert_called_once()
    assert len(await _rows(ChatSession)) == 1
    assert len(await _rows(ChatMessage)) == 2


@pytest.mark.asyncio
async def test_qna_pass1_exhausted_falls_back_to_dual_tools(ask):
    response, models, _ = await ask(pass1=[_429(), _429(), _429()])

    assert response.status_code == 200, response.text
    assert models.calls == {"pass1": 3, "final": 1}
    assert len(models.configs["final"].tools) == 2


@pytest.mark.asyncio
async def test_qna_both_exhausted_is_503_and_drops_empty_session(ask):
    response, models, _ = await ask(
        pass1=[_429(), _429(), _429()],
        final=[_503(), _503(), _503()],
    )

    # 최종 답변의 503 소진은 503 과 Retry-After 로 안내한다 (#496)
    assert response.status_code == 503, response.text
    assert response.headers["retry-after"] == "30"
    assert response.json() == {"detail": CODES["MODEL_OVERLOADED"][1]}
    assert models.calls == {"pass1": 3, "final": 3}
    assert await _rows(ChatMessage) == []
    assert await _rows(ChatSession) == []


@pytest.mark.asyncio
async def test_qna_final_429_exhausted_is_429_and_drops_empty_session(ask):
    response, models, _ = await ask(final=[_429(), _429(), _429()])

    assert response.status_code == 429, response.text
    assert response.headers["retry-after"] == "30"
    assert response.json() == {"detail": CODES["RESOURCE_EXHAUSTED"][1]}
    assert models.calls == {"pass1": 1, "final": 3}
    assert await _rows(ChatMessage) == []
    assert await _rows(ChatSession) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error, status",
    zip(NOT_RETRIED, [504, 500, 500]),
    ids=["504", "400", "403"],
)
async def test_qna_final_non_transient_error_is_not_retried(ask, error, status):
    response, models, _ = await ask(final=[error()])

    assert response.status_code == status, response.text
    assert models.calls == {"pass1": 1, "final": 1}
    assert await _rows(ChatSession) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("error", NOT_RETRIED)
async def test_qna_pass1_non_transient_error_falls_back_once(ask, error):
    response, models, _ = await ask(pass1=[error()])

    assert response.status_code == 200, response.text
    assert models.calls == {"pass1": 1, "final": 1}


@pytest.mark.asyncio
async def test_qna_save_failure_does_not_call_model_again(ask):
    with patch(
        "app.services.qna_service.QnAService._save_messages",
        AsyncMock(side_effect=RuntimeError("db down")),
    ):
        response, models, _ = await ask()

    assert response.status_code == 500, response.text
    assert models.calls == {"pass1": 1, "final": 1}
    assert await _rows(ChatSession) == []


@pytest.mark.asyncio
async def test_qna_429_quota_fields_stay_out_of_the_response(ask, caplog):
    """#497: 한도 이름·권장 대기는 로그에만 남고 응답에는 실리지 않는다."""
    body = {
        "error": {
            "code": 429,
            "message": "x",
            "details": [
                {"violations": [{"quotaId": "Q-1", "quotaMetric": "m/q"}]},
                {"retryDelay": "37s"},
            ],
        }
    }

    def quota_429():
        return genai_errors.ClientError(429, body, MagicMock())

    response, models, _ = await ask(final=[quota_429() for _ in range(3)])

    assert response.status_code >= 400, response.text
    assert models.calls["final"] == 3
    assert "quotaId=Q-1 quotaMetric=m/q retryDelay=37s" in caplog.text
    for word in ("quotaId", "Q-1", "m/q", "retryDelay", "37s"):
        assert word not in response.text


# --- 평가: 기준 검색(search_in_store) + 최종 평가 ----------------------------


def _eval_stage(contents, config):
    return "search" if config.tools else "eval"


def _eval_service(**errors):
    models = FakeModels(_eval_stage, errors)
    client = SimpleNamespace(models=models, file_search_stores=Mock())
    client.file_search_stores.list = Mock(
        return_value=[SimpleNamespace(display_name="rubric", name="fs/r")]
    )
    file_search = FileSearchService.__new__(FileSearchService)
    file_search.client = client
    file_search._extract_citations = Mock(return_value=[{"title": "기준"}])
    criteria = CriteriaVectorService.__new__(CriteriaVectorService)
    criteria.file_search_service = file_search
    criteria.store_name = "rubric"

    service = EvaluationService.__new__(EvaluationService)
    service.client = client
    service.eval_model_name = "m"
    service.criteria_vector = criteria
    service.prompt_loader = Mock(get_prompt=Mock(return_value="system"))
    service.prompt_builder = Mock()
    service.prompt_builder.build_evaluation_prompt = Mock(return_value="P")
    service.prompt_builder.parse_evaluation_response = Mock(
        return_value={"feedback": "좋음"}
    )
    service._generate_markdown_report = Mock(return_value="# 보고서")
    service.analysis_storage = Mock()
    service.analysis_storage.save_analysis = Mock(
        return_value={"file_path": "p.md", "filename": "p.md"}
    )
    return service, models


async def _evaluate(service):
    test_app = FastAPI()
    test_app.include_router(evaluations.router)
    test_app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=1, username="u"
    )
    with (
        patch.object(evaluations, "EvaluationService", return_value=service),
        patch.object(
            CriteriaVectorService,
            "active_stable_id_filter",
            AsyncMock(return_value='stable_id="A"'),
        ),
    ):
        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            return await client.post(
                "/api/evaluations", json={"lessonplan_filename": "plan.pdf"}
            )


@pytest.mark.asyncio
async def test_evaluation_first_responses_call_each_stage_once():
    service, models = _eval_service()

    response = await _evaluate(service)

    assert response.status_code == 201, response.text
    assert models.calls == {"search": 1, "eval": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["search", "eval"])
@pytest.mark.parametrize("error", TRANSIENT)
async def test_evaluation_transient_error_once_is_retried(stage, error):
    service, models = _eval_service(**{stage: [error()]})

    response = await _evaluate(service)

    assert response.status_code == 201, response.text
    other = "eval" if stage == "search" else "search"
    assert models.calls == {stage: 2, other: 1}
    service.criteria_vector.file_search_service.client.file_search_stores.list.assert_called_once()
    service.analysis_storage.save_analysis.assert_called_once()


@pytest.mark.asyncio
async def test_evaluation_search_and_eval_both_retried_saves_once():
    service, models = _eval_service(search=[_503()], eval=[_503()])

    response = await _evaluate(service)

    assert response.status_code == 201, response.text
    assert models.calls == {"search": 2, "eval": 2}
    service.analysis_storage.save_analysis.assert_called_once()


@pytest.mark.asyncio
async def test_evaluation_exhausted_is_500_and_saves_nothing():
    service, models = _eval_service(eval=[_503(), _503(), _503()])

    response = await _evaluate(service)

    assert response.status_code == 500, response.text
    assert models.calls == {"search": 1, "eval": 3}
    service.analysis_storage.save_analysis.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["search", "eval"])
@pytest.mark.parametrize("error", NOT_RETRIED)
async def test_evaluation_non_transient_error_is_not_retried(stage, error):
    service, models = _eval_service(**{stage: [error()]})

    response = await _evaluate(service)

    assert response.status_code == 500, response.text
    assert models.calls[stage] == 1
    service.analysis_storage.save_analysis.assert_not_called()


@pytest.mark.asyncio
async def test_evaluation_parse_or_save_failure_does_not_call_model_again():
    service, models = _eval_service()
    service.prompt_builder.parse_evaluation_response.side_effect = RuntimeError
    assert (await _evaluate(service)).status_code == 500
    assert models.calls == {"search": 1, "eval": 1}

    service, models = _eval_service()
    service.analysis_storage.save_analysis.side_effect = OSError("disk")
    assert (await _evaluate(service)).status_code == 500
    assert models.calls == {"search": 1, "eval": 1}


@pytest.mark.asyncio
async def test_qna_exhausted_first_request_keeps_session_another_tab_used(
    tmp_path, monkeypatch
):
    """A가 백오프로 멈춘 사이 B가 같은 세션에 답을 남기면, A가 소진돼도 남는다."""
    import asyncio
    import threading

    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    file_engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/qna.db")
    file_session = async_sessionmaker(
        file_engine, class_=AsyncSession, expire_on_commit=False
    )
    async with file_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with file_session() as db:
        owner = User(
            username="tab_user",
            nickname="Tab User",
            hashed_password="hashed",
            is_admin=False,
        )
        db.add(owner)
        await db.commit()
        # 색인된 업로드가 있어야 질문할 수 있다 (#468)
        db.add(
            LessonPlanUpload(
                user_id=owner.id,
                filename="plan.pdf",
                original_filename="plan.pdf",
                fs_document_id="documents/d",
                fs_store_id="fileSearchStores/d",
            )
        )
        await db.commit()

    async def file_db():
        async with file_session() as database:
            yield database

    test_app = FastAPI()
    test_app.include_router(qna.router)
    test_app.dependency_overrides[get_db] = file_db
    test_app.dependency_overrides[get_current_user] = lambda: owner

    # A의 첫 백오프(스레드 안의 time.sleep)에서만 멈춘다
    paused, resume = threading.Event(), threading.Event()

    def first_backoff_blocks(seconds):
        if not paused.is_set():
            paused.set()
            assert resume.wait(10)

    monkeypatch.setattr(time, "sleep", first_backoff_blocks)

    async def rows(model):
        async with file_session() as db:
            return (await db.execute(select(model))).scalars().all()

    models = FakeModels(_qna_stage, {"final": [_503()]})
    try:
        with (
            patch(
                "app.services.qna_service.genai.Client",
                return_value=SimpleNamespace(models=models),
            ),
            patch("app.services.qna_service.FileSearchService") as fs_cls,
            patch("app.services.qna_service.PromptLoaderService") as pl_cls,
            patch(
                "app.services.criteria_context_service."
                "build_criteria_context_or_notice",
                AsyncMock(return_value=(None, None)),
            ),
            patch.object(
                CriteriaVectorService,
                "active_stable_id_filter",
                AsyncMock(return_value='stable_id="A"'),
            ),
        ):
            fs_cls.return_value.get_rubric_store_id = Mock(
                return_value="fileSearchStores/r"
            )
            pl_cls.return_value.get_prompt = Mock(return_value="system")
            async with AsyncClient(
                transport=ASGITransport(app=test_app),
                base_url="http://testserver",
            ) as client:

                def post():
                    return client.post(
                        f"/api/qna/{DOC}",
                        json={"question": "이 수업을 평가해줘"},
                    )

                request_a = asyncio.create_task(post())
                assert await asyncio.to_thread(paused.wait, 10)

                response_b = await post()
                assert response_b.status_code == 200, response_b.text
                assert len(await rows(ChatMessage)) == 2

                models.errors["final"] = [_503(), _503()]
                resume.set()
                response_a = await request_a

        assert response_a.status_code == 503, response_a.text
        assert models.calls["final"] == 4  # A 3회 + B 1회
        sessions = await rows(ChatSession)
        assert [s.id for s in sessions] == [response_b.json()["session_id"]]
        assert len(await rows(ChatMessage)) == 2
    finally:
        resume.set()
        await file_engine.dispose()


@pytest.mark.asyncio
async def test_evaluation_criteria_search_failure_hides_sdk_text(caplog):
    """#485: 평가의 search_criteria() 가 스토어 목록 SDK 403 으로 실패해도 로그에 원문이 없다."""
    service, _ = _eval_service()
    service.criteria_vector.file_search_service.client.file_search_stores.list = Mock(
        side_effect=genai_errors.ClientError(
            403, {"error": {"code": 403, "message": "sensitive-marker"}}
        )
    )

    with pytest.raises(Exception):
        await service.run_evaluation(user_id=1, lessonplan_filename="plan.pdf")

    assert "평가 실행 실패: ClientError 403" in caplog.text
    assert "sensitive-marker" not in caplog.text


# --- 평가 경로: SDK·전송·DB 오류 원문은 응답에도 로그에도 남기지 않는다 (#494) --

MARK = "sensitive-marker-494"
NO_CRITERIA = "활성화된 평가 기준이 없습니다. 관리자에게 문의하세요."
EVAL_500 = "평가 실행 중 오류가 발생했습니다."


def _sdk_403():
    return genai_errors.ClientError(
        403, {"error": {"code": 403, "message": MARK}}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "make, status, detail, logged",
    [
        (_sdk_403, 500, EVAL_500, "평가 실행 실패: ClientError 403"),
        (
            lambda: httpx.ConnectError(MARK),
            500,
            EVAL_500,
            "평가 실행 실패: ConnectError",
        ),
        (
            lambda: IntegrityError(
                "INSERT INTO t VALUES (?)", (MARK,), Exception(MARK)
            ),
            500,
            EVAL_500,
            "평가 실행 실패: IntegrityError",
        ),
        (
            # SDK 가 JSON 이 아닌 응답 본문을 글에 넣어 올리는 ValueError
            lambda: genai_errors.UnknownApiResponseError(
                f"Failed to parse response as JSON. Raw response: {MARK}"
            ),
            400,
            "UnknownApiResponseError",
            "평가 실행 실패 (잘못된 요청): UnknownApiResponseError",
        ),
        (
            lambda: ValueError(NO_CRITERIA),
            400,
            NO_CRITERIA,
            f"평가 실행 실패 (잘못된 요청): {NO_CRITERIA}",
        ),
    ],
    ids=["sdk", "transport", "db", "sdk-unparsable", "app-text"],
)
async def test_evaluation_route_keeps_raw_error_text_out(
    caplog, make, status, detail, logged
):
    service = SimpleNamespace(run_evaluation=AsyncMock(side_effect=make()))

    response = await _evaluate(service)

    assert response.status_code == status, response.text
    assert response.json() == {"detail": detail}
    assert logged in caplog.text
    assert MARK not in caplog.text
    assert "Traceback" not in caplog.text


@pytest.mark.asyncio
async def test_evaluation_call_failure_log_hides_sdk_text(caplog):
    service, _ = _eval_service(eval=[_sdk_403()])

    with pytest.raises(genai_errors.ClientError):
        await service._execute_evaluation("P")

    assert "Gemini API 호출 실패: ClientError 403" in caplog.text
    assert MARK not in caplog.text
