"""QnA는 사전 검색 없이 답하고, 참고 문서의 평가기준 이름은 2패스 근거 청크에서만 낸다 (#527, #521)"""

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.db import Base
from app.models.chat_messages import ChatMessage, MessageRole
from app.models.chat_sessions import ChatSession
from app.models.criteria import Criteria
from app.models.lessonplan_uploads import LessonPlanUpload
from app.models.users import User
from app.repositories.app_state_repository import (
    KEY_SYNC_STATE,
    AppStateRepository,
)
from app.services.criteria_vector_service import CriteriaVectorService
from app.services.file_search_service import FileSearchService
from app.services.lessonplan_analysis_service import (
    _LESSONPLAN_RETRIEVE_QUERY,
)
from app.services.qna_service import QnAService, citation_source_titles
from app.services.simulation import lessonplan_source

USER_STORE, RUBRIC_STORE = "fileSearchStores/user", "fileSearchStores/rubric"
ACTIVE_FILTER = 'stable_id="SID1"'
PLAN_TITLE = "lessonplan_ko.pdf"
Q_EVAL = "평가기준에 비추어 이 지도안의 평가 계획은 적절한가요?"
Q_PLAIN = "이 수업에서 학생들이 어려워할 부분은?"
C1, C2 = "1_초등정보교육과정.pdf", "2_수업설계루브릭.pdf"
C1_TWIN = "1_중등정보교육과정.pdf"  # 업로드 이름이 C1과 같은 1_.pdf 가 된다
_NO_USAGE = object()


def _response(text, titles=(), usage=_NO_USAGE):
    chunks = [
        SimpleNamespace(retrieved_context=SimpleNamespace(title=t, text="원문"))
        for t in titles
    ]
    response = SimpleNamespace(
        text=text,
        candidates=(
            [
                SimpleNamespace(
                    grounding_metadata=SimpleNamespace(grounding_chunks=chunks)
                )
            ]
            if chunks
            else []
        ),
    )
    if usage is not _NO_USAGE:
        response.usage_metadata = usage
    return response


class _FakeGenai:
    """generate_content 를 단계(presearch/pass1/final)로 나눠 기록한다."""

    def __init__(self):
        self.calls = []
        self.lesson_text = "평가 계획: 관찰 평가(상·중·하)"
        self.final = _response("답변")
        self.on_final = None  # 2패스 응답 전에 부르는 훅 (워커 스레드)
        self.models = SimpleNamespace(generate_content=self._generate)
        self.file_search_stores = SimpleNamespace(
            list=lambda **kwargs: [
                SimpleNamespace(
                    display_name=settings.FS_RUBRIC_STORE_NAME,
                    name=RUBRIC_STORE,
                )
            ]
        )

    def _generate(self, model=None, contents=None, config=None, **kwargs):
        if contents == _LESSONPLAN_RETRIEVE_QUERY:
            stage = "pass1"
            response = _response(self.lesson_text, [PLAN_TITLE])
        elif config.system_instruction:
            stage, response = "final", self.final
            if self.on_final:
                self.on_final()
        else:
            # 질문 문장만 평가기준 스토어에 보내는 사전 검색 (#527 에서 없앴다)
            stage = "presearch"
            response = _response(
                "특정 지도안이 제시되지 않아 일반적인 기준을 안내합니다.",
                ["1_.pdf"],
            )
        self.calls.append(
            SimpleNamespace(stage=stage, contents=contents, config=config)
        )
        return response

    def stages(self):
        return [c.stage for c in self.calls]

    def final_call(self):
        return self.calls[-1]


def _stores(call):
    return [
        t.file_search.file_search_store_names for t in call.config.tools or []
    ]


@pytest_asyncio.fixture
async def qna(monkeypatch):
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with maker() as db:
        user = User(username="u527", nickname="u", hashed_password="h")
        db.add(user)
        await db.flush()
        db.add(
            LessonPlanUpload(
                user_id=user.id,
                filename="plan.pdf",
                original_filename=PLAN_TITLE,
                fs_document_id=f"{USER_STORE}/documents/d",
                fs_store_id=USER_STORE,
            )
        )
        session = ChatSession(user_id=user.id, title=PLAN_TITLE)
        db.add(session)
        await AppStateRepository(db=db).set(KEY_SYNC_STATE, "ok")
        await db.commit()

    fake = _FakeGenai()
    # 사전 검색이 되살아나면 실제 호출 대신 이 대역으로 들어와 세어진다
    monkeypatch.setattr(FileSearchService, "_client", fake)
    active_filter = AsyncMock(return_value=ACTIVE_FILTER)
    searched = []  # alias_map 의 활성 stable_id: 2패스 필터에 든다

    async def add_criteria(title, alias=None, status="active"):
        async with maker() as db:
            sid = f"SID{await db.scalar(select(func.count(Criteria.id))) + 1}"
            if status == "active":
                searched.append(sid)
                eqs = [f'stable_id="{s}"' for s in searched]
                active_filter.return_value = (
                    eqs[0] if len(eqs) == 1 else f"({' OR '.join(eqs)})"
                )
            row = Criteria(
                title=title,
                display_alias=alias,
                status=status,
                stable_id=sid,
                file_size=1,
                file_path=f"/srv/criteria/{title}",
                uploaded_by="admin",
            )
            db.add(row)
            await db.commit()
            return row.id

    async def set_status(cid, status):
        async with maker() as db:
            (await db.get(Criteria, cid)).status = status
            await db.commit()

    async def update_criteria(cid, **values):
        async with maker() as db:
            row = await db.get(Criteria, cid)
            for key, value in values.items():
                setattr(row, key, value)
            await db.commit()

    async def delete_criteria(cid):
        async with maker() as db:
            await db.delete(await db.get(Criteria, cid))
            await db.commit()

    async def set_sync_state(value):
        async with maker() as db:
            await AppStateRepository(db=db).set(KEY_SYNC_STATE, value)
            await db.commit()

    async def ask(question, history=None):
        with (
            patch("app.services.qna_service.genai.Client", return_value=fake),
            patch("app.services.qna_service.FileSearchService") as fs_cls,
            patch.object(
                CriteriaVectorService, "active_stable_id_filter", active_filter
            ),
        ):
            fs_cls.return_value.get_rubric_store_id = MagicMock(
                return_value=RUBRIC_STORE
            )
            async with maker() as db:
                service = QnAService(db)
                service.prompt_loader.get_prompt = MagicMock(
                    return_value="system"
                )
                if history is not None:
                    service.get_conversation_history = AsyncMock(
                        return_value=history
                    )
                result = await service.ask_question(
                    session_id=session.id,
                    question=question,
                    user_id=user.id,
                    username="u527",
                )
                await db.commit()
        async with maker() as db:
            saved = (
                (
                    await db.execute(
                        select(ChatMessage)
                        .where(ChatMessage.role == MessageRole.ASSISTANT)
                        .order_by(ChatMessage.id.desc())
                    )
                )
                .scalars()
                .first()
            )
        return result, saved

    yield SimpleNamespace(
        ask=ask,
        fake=fake,
        add_criteria=add_criteria,
        set_status=set_status,
        update_criteria=update_criteria,
        delete_criteria=delete_criteria,
        set_sync_state=set_sync_state,
        active_filter=active_filter,
    )
    await engine.dispose()


def _saved_criteria(saved):
    return saved.citations["criteria"], json.loads(saved.used_criteria_ids)


async def test_plain_question_is_one_call_without_presearch(qna):
    await qna.add_criteria(C1)

    result, _ = await qna.ask(Q_PLAIN)

    assert qna.fake.stages() == ["final"]
    assert _stores(qna.fake.final_call()) == [[USER_STORE]]
    assert "평가기준 컨텍스트" not in qna.fake.final_call().contents
    assert result["criteria_notice"] is None


async def test_evaluation_question_is_two_calls_and_contents_have_no_presearch(
    qna,
):
    await qna.add_criteria(C1)

    await qna.ask(
        Q_EVAL, history=[{"question": "이전 질문", "answer": "이전 답"}]
    )

    assert qna.fake.stages() == ["pass1", "final"]
    final = qna.fake.final_call()
    assert _stores(final) == [[RUBRIC_STORE]]
    assert final.config.tools[0].file_search.metadata_filter == ACTIVE_FILTER
    assert final.config.temperature == settings.QNA_TEMPERATURE
    # 역할 지시문 바로 뒤에 이전 대화, 질문, 지도안 원문이 온다
    role_prompt, rest = final.contents.split("\n\n**이전 대화:**\n")
    assert role_prompt.startswith("\n\n**평가기준 문서를 참고하여")
    assert role_prompt.endswith("내부 식별자는 답변에 쓰지 마세요.\n")
    assert rest == (
        "Q: 이전 질문\nA: 이전 답\n"
        f"\n\n**질문:** {Q_EVAL}"
        "\n\n**질의 대상 수업 지도안 원문 "
        "(답변 근거는 반드시 여기서 찾으세요):**"
        f"\n---\n{qna.fake.lesson_text}\n---"
    )


@pytest.mark.parametrize("alias", [None, "초등 정보 교육과정"])
async def test_pass2_chunks_name_the_single_active_criterion(qna, alias):
    cid = await qna.add_criteria(C1, alias=alias)
    await qna.add_criteria("1_옛기준.pdf", status="archived")
    qna.fake.final = _response("답변", ["1_.pdf", "1_.pdf"])

    result, saved = await qna.ask(Q_EVAL)

    shown = alias or C1
    assert result["sources"] == [shown, PLAN_TITLE]
    assert _saved_criteria(saved) == (
        [{"id": cid, "title": shown, "type": "criteria"}],
        [cid],
    )


@pytest.mark.parametrize(
    "titles, chunk_title, expected",
    [
        ((C1, C2), "2_.pdf", [C2]),  # 하나와만 같다
        ((C1, C1_TWIN), "1_.pdf", [C1, C1_TWIN]),  # 둘 다 같다
        ((C1, C2), "other.pdf", [C1, C2]),  # 어느 것과도 같지 않다
    ],
)
async def test_pass2_chunk_title_selects_among_active_criteria(
    qna, titles, chunk_title, expected
):
    ids = {title: await qna.add_criteria(title) for title in titles}
    await qna.add_criteria("2_옛루브릭.pdf", status="archived")
    qna.fake.final = _response("답변", [chunk_title])

    result, saved = await qna.ask(Q_EVAL)

    assert result["sources"] == [*expected, PLAN_TITLE]
    criteria, used_ids = _saved_criteria(saved)
    assert [c["title"] for c in criteria] == expected
    assert used_ids == [ids[title] for title in expected]


@pytest.mark.parametrize(
    "usage",
    [SimpleNamespace(tool_use_prompt_token_count=8001), None],
    ids=["searched-without-chunks", "not-searched"],
)
async def test_no_pass2_chunks_lists_only_the_lesson_plan(qna, usage):
    await qna.add_criteria(C1)
    qna.fake.final = _response("답변", usage=usage)

    result, saved = await qna.ask(Q_EVAL)

    assert qna.fake.stages() == ["pass1", "final"]
    assert result["sources"] == [PLAN_TITLE]
    assert _saved_criteria(saved) == ([], [])


async def test_pass1_empty_fallback_uses_user_store_only_and_names_no_criteria(
    qna,
):
    await qna.add_criteria(C1)
    qna.fake.lesson_text = ""
    qna.fake.final = _response("답변", ["1_.pdf"])

    result, saved = await qna.ask(Q_EVAL)

    assert qna.fake.stages() == ["pass1", "final"]
    assert _stores(qna.fake.final_call()) == [[USER_STORE]]
    assert result["sources"] == [PLAN_TITLE]
    assert _saved_criteria(saved) == ([], [])


@pytest.mark.parametrize(
    "sync_state, active_filter, notice",
    [
        ("needs_resync", ACTIVE_FILTER, "평가기준 동기화가 필요합니다."),
        ("ok", None, "활성 평가기준이 없습니다."),
    ],
)
async def test_criteria_notice_rules_are_unchanged(
    qna, sync_state, active_filter, notice
):
    await qna.add_criteria(C1)
    await qna.set_sync_state(sync_state)
    qna.active_filter.return_value = active_filter

    result, saved = await qna.ask(Q_EVAL)

    assert result["criteria_notice"] == notice
    assert qna.fake.stages() == ["final"]
    assert _stores(qna.fake.final_call()) == [[USER_STORE]]
    assert f"[{notice}]" in qna.fake.final_call().contents
    assert _saved_criteria(saved) == ([], [])


@pytest.mark.parametrize(
    "titles, usage, expected",
    [
        (
            ["1_.pdf"],
            SimpleNamespace(tool_use_prompt_token_count=8460),
            "QnA 2패스 grounding titles: ['1_.pdf'] "
            "grounding_chunks=1 tool_tokens=8460",
        ),
        (
            [],
            None,
            "QnA 2패스 grounding titles: [] grounding_chunks=0 tool_tokens=None",
        ),
        (
            [],
            _NO_USAGE,
            "QnA 2패스 grounding titles: [] grounding_chunks=0 tool_tokens=None",
        ),
    ],
    ids=["grounded", "usage-none", "usage-missing"],
)
async def test_pass2_log_line_has_chunk_count_and_tool_tokens(
    qna, caplog, titles, usage, expected
):
    await qna.add_criteria(C1)
    qna.fake.final = _response("답변", titles, usage=usage)

    with caplog.at_level(logging.INFO, logger="app.services.qna_service"):
        await qna.ask(Q_EVAL)

    lines = [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("QnA 2패스")
    ]
    assert lines == [expected]


def _during_pass2(coro_fn):
    """2패스 호출(워커 스레드) 도중 이벤트 루프에서 DB를 바꾼다."""
    loop = asyncio.get_running_loop()
    return lambda: asyncio.run_coroutine_threadsafe(coro_fn(), loop).result()


async def test_criterion_activated_during_pass2_is_not_named(qna):
    cid = await qna.add_criteria(C1)
    twin = await qna.add_criteria(C1_TWIN, status="uploaded")
    qna.fake.final = _response("답변", ["1_.pdf"])
    # 필터(SID1)를 만든 뒤, 응답 전에 관리자가 같은 이름이 되는 기준을 활성화한다
    qna.fake.on_final = _during_pass2(lambda: qna.set_status(twin, "active"))

    result, saved = await qna.ask(Q_EVAL)

    assert qna.fake.final_call().config.tools[
        0
    ].file_search.metadata_filter == ('stable_id="SID1"')
    assert result["sources"] == [C1, PLAN_TITLE]
    assert _saved_criteria(saved) == (
        [{"id": cid, "title": C1, "type": "criteria"}],
        [cid],
    )


async def test_criterion_archived_during_pass2_is_still_named(qna):
    cid = await qna.add_criteria(C1)
    qna.fake.final = _response("답변", ["1_.pdf"])
    # 검색한 기준은 응답 전에 비활성으로 바뀌어도 그 답변의 근거다
    qna.fake.on_final = _during_pass2(lambda: qna.set_status(cid, "archived"))

    result, saved = await qna.ask(Q_EVAL)

    assert result["sources"] == [C1, PLAN_TITLE]
    assert _saved_criteria(saved) == (
        [{"id": cid, "title": C1, "type": "criteria"}],
        [cid],
    )


async def test_criterion_deleted_during_pass2_does_not_name_another(qna):
    cid = await qna.add_criteria(C1)
    await qna.add_criteria(C2)
    qna.fake.final = _response("답변", ["1_.pdf"])
    # 2패스가 찾은 기준이 응답 전에 삭제돼도 남은 다른 기준을 출처로 내지 않는다
    qna.fake.on_final = _during_pass2(lambda: qna.delete_criteria(cid))

    result, saved = await qna.ask(Q_EVAL)

    assert result["sources"] == [C1, PLAN_TITLE]
    assert _saved_criteria(saved) == (
        [{"id": cid, "title": C1, "type": "criteria"}],
        [cid],
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"display_alias": "바뀐 별칭"},
        {"title": "3_새이름.pdf", "display_alias": None},
    ],
    ids=["alias", "title"],
)
async def test_criterion_renamed_during_pass2_keeps_snapshot_name(qna, changes):
    cid = await qna.add_criteria(C1, alias="초등 정보 교육과정")
    await qna.add_criteria(C2)
    qna.fake.final = _response("답변", ["1_.pdf"])
    qna.fake.on_final = _during_pass2(
        lambda: qna.update_criteria(cid, **changes)
    )

    result, saved = await qna.ask(Q_EVAL)

    assert result["sources"] == ["초등 정보 교육과정", PLAN_TITLE]
    assert _saved_criteria(saved) == (
        [{"id": cid, "title": "초등 정보 교육과정", "type": "criteria"}],
        [cid],
    )


# --- #534: 평가성 질문은 저장된 PDF 전문을 넣고 1패스를 건너뛴다 -------------

# 앞뒤 공백도 그대로 넣는다 (분석 경로 #518 과 같은 글자 수)
PDF_TEXT = (
    " \n성취기준 [5정02-03] [5정04-02] [6사01-05]\n"
    "학습목표 공공데이터로 인구 변화를 설명할 수 있다.\n"
)
PLAN_BLOCK = (
    "\n\n**질의 대상 수업 지도안 원문 "
    "(답변 근거는 반드시 여기서 찾으세요):**"
    "\n---\n{}\n---"
)


@pytest.fixture
def stored_pdf(monkeypatch):
    """저장된 PDF 읽기 대역. text 가 예외면 던진다."""
    state = SimpleNamespace(text=PDF_TEXT, filenames=[], on_loop=[])

    def extract_text(upload):
        state.filenames.append(upload.filename)
        try:
            asyncio.get_running_loop()
            state.on_loop.append(True)
        except RuntimeError:
            state.on_loop.append(False)
        if isinstance(state.text, Exception):
            raise state.text
        return state.text

    monkeypatch.setattr(lessonplan_source, "extract_text", extract_text)
    return state


def _service_log(caplog, level):
    return [
        logging.Formatter().format(r)
        for r in caplog.records
        if r.name == "app.services.qna_service" and r.levelno >= level
    ]


async def test_stored_pdf_text_is_one_call_with_the_criteria_tool(
    qna, stored_pdf, caplog
):
    await qna.add_criteria(C1)

    with caplog.at_level(logging.INFO, logger="app.services.qna_service"):
        await qna.ask(Q_EVAL)

    assert qna.fake.stages() == ["final"]
    final = qna.fake.final_call()
    assert _stores(final) == [[RUBRIC_STORE]]
    assert final.config.tools[0].file_search.metadata_filter == ACTIVE_FILTER
    assert final.contents.endswith(
        f"\n\n**질문:** {Q_EVAL}" + PLAN_BLOCK.format(PDF_TEXT)
    )
    assert stored_pdf.filenames == ["plan.pdf"]
    assert stored_pdf.on_loop == [False]  # asyncio.to_thread
    assert [
        line
        for line in _service_log(caplog, logging.INFO)
        if line.startswith("QnA 지도안 PDF")
    ] == [f"QnA 지도안 PDF 텍스트 chars={len(PDF_TEXT)}"]


async def test_stored_pdf_answer_without_chunks_lists_the_lesson_plan(
    qna, stored_pdf
):
    await qna.add_criteria(C1)

    result, saved = await qna.ask(Q_EVAL)

    assert result["sources"] == [PLAN_TITLE]
    assert result["citations"] is None
    assert _saved_criteria(saved) == ([], [])
    # 히스토리 조회(routers/qna.py)는 저장된 citations 로 출처를 만든다
    assert citation_source_titles(saved.citations, PLAN_TITLE) == [PLAN_TITLE]


async def test_stored_pdf_answer_with_criteria_chunks_names_both(
    qna, stored_pdf
):
    cid = await qna.add_criteria(C1)
    qna.fake.final = _response("답변", ["1_.pdf"])

    result, saved = await qna.ask(Q_EVAL)

    assert qna.fake.stages() == ["final"]
    assert result["sources"] == [C1, PLAN_TITLE]
    assert _saved_criteria(saved) == (
        [{"id": cid, "title": C1, "type": "criteria"}],
        [cid],
    )
    assert citation_source_titles(saved.citations, PLAN_TITLE) == [
        C1,
        PLAN_TITLE,
    ]


@pytest.mark.parametrize(
    "text, warnings",
    [
        ("", []),
        ("\n \n", []),
        (
            RuntimeError("sensitive-marker"),
            ["QnA 지도안 PDF 읽기 실패: RuntimeError"],
        ),
    ],
    ids=["no-file", "blank", "raises"],
)
async def test_unreadable_pdf_uses_pass1_as_before(
    qna, stored_pdf, caplog, text, warnings
):
    await qna.add_criteria(C1)
    stored_pdf.text = text

    with caplog.at_level(logging.INFO, logger="app.services.qna_service"):
        result, saved = await qna.ask(Q_EVAL)

    assert qna.fake.stages() == ["pass1", "final"]
    final = qna.fake.final_call()
    assert _stores(final) == [[RUBRIC_STORE]]
    assert final.contents.endswith(PLAN_BLOCK.format(qna.fake.lesson_text))
    assert result["sources"] == [PLAN_TITLE]  # 1패스 청크
    assert set(saved.citations) == {"documents", "criteria"}
    # 읽기 실패는 예외 종류만 한 줄 남긴다 (traceback 없음)
    assert _service_log(caplog, logging.WARNING) == warnings


@pytest.mark.parametrize(
    "question, sync_state",
    [(Q_PLAIN, "ok"), (Q_EVAL, "needs_resync")],
    ids=["plain", "criteria-notice"],
)
async def test_pdf_is_not_read_when_the_criteria_tool_is_not_used(
    qna, stored_pdf, question, sync_state
):
    await qna.add_criteria(C1)
    await qna.set_sync_state(sync_state)

    result, saved = await qna.ask(question)

    assert stored_pdf.filenames == []
    assert qna.fake.stages() == ["final"]
    final = qna.fake.final_call()
    assert _stores(final) == [[USER_STORE]]
    assert "질의 대상 수업 지도안 원문" not in final.contents
    assert result["sources"] == []
    assert set(saved.citations) == {"documents", "criteria"}
