"""analyze 성공 응답 전에 보고서 행이 커밋되어야 한다 (#220).

FastAPI 0.121은 yield 의존성 종료(get_db의 commit)를 응답 뒤에 돌린다.
라우트가 직접 commit하지 않으면 클라이언트의 즉시 목록 조회가 0건을 읽는다.
"""

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool

from app.db import Base, get_db
from app.dependencies import get_current_user
from app.models.analysis_reports import AnalysisReport
from app.models.users import User
from app.routers import lessonplan_analysis

engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
SessionLocal = async_sessionmaker(
    engine, class_=AsyncSession, expire_on_commit=False
)


async def override_get_db():
    # teardown에서 commit하지 않는다: 라우트가 응답 전에 커밋해야만 남는다
    async with SessionLocal() as database:
        yield database


@pytest_asyncio.fixture
async def user():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    async with SessionLocal() as db:
        row = User(
            username="report_user",
            nickname="Report User",
            hashed_password="hashed",
            is_admin=False,
        )
        db.add(row)
        await db.commit()
    yield row
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest_asyncio.fixture
async def client(user):
    test_app = FastAPI()
    test_app.include_router(lessonplan_analysis.router)
    test_app.dependency_overrides[get_db] = override_get_db
    test_app.dependency_overrides[get_current_user] = lambda: user
    async with AsyncClient(
        transport=ASGITransport(app=test_app),
        base_url="http://testserver",
    ) as async_client:
        yield async_client


@pytest.mark.asyncio
async def test_analyze_commits_report_before_response(
    client, user, monkeypatch
):
    async def fake_analyze(self, session_id, user_id):
        self.db.add(
            AnalysisReport(
                user_id=user_id,
                lessonplan_filename="1_plan.pdf",
                report_filename="1_plan_reports.md",
                report_path="reports/1_plan_reports.md",
            )
        )
        await self.db.flush()
        return {"success": True, "report": "# 보고서"}

    monkeypatch.setattr(
        lessonplan_analysis.LessonPlanAnalysisService,
        "analyze_lesson_plan",
        fake_analyze,
    )

    response = await client.post(
        "/api/lessonplan/analyze", json={"session_id": 1}
    )
    assert response.status_code == 200, response.text

    async with SessionLocal() as db:
        rows = (await db.execute(select(AnalysisReport))).scalars().all()
    assert [r.user_id for r in rows] == [user.id]


@pytest.mark.asyncio
async def test_commit_failure_is_500_and_logs_kind_only(
    client, monkeypatch, caplog
):
    """#494: 분석 뒤 commit 이 DB 오류를 내면 500 이고 로그에 SQL·값이 없다."""
    mark = "sensitive-marker-494"

    async def fake_analyze(self, session_id, user_id):
        return {"success": True, "report": "# 보고서"}

    async def failing_commit(self):
        raise OperationalError(
            "INSERT INTO t VALUES (?)", (mark,), Exception(mark)
        )

    monkeypatch.setattr(
        lessonplan_analysis.LessonPlanAnalysisService,
        "analyze_lesson_plan",
        fake_analyze,
    )
    monkeypatch.setattr(AsyncSession, "commit", failing_commit)

    response = await client.post(
        "/api/lessonplan/analyze", json={"session_id": 1}
    )

    assert response.status_code == 500, response.text
    assert response.json() == {"detail": "분석 중 오류가 발생했습니다."}
    assert "지도안 분석 실패: OperationalError" in caplog.text
    assert mark not in caplog.text
    assert "Traceback" not in caplog.text
