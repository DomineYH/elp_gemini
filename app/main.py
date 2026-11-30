"""
FastAPI 애플리케이션 메인 엔트리포인트
미들웨어, 라우터, 예외 핸들러 설정
"""

import asyncio
import logging

from fastapi import FastAPI, Request
from fastapi.exception_handlers import (
    http_exception_handler as default_http_handler,
)
from fastapi.exception_handlers import (
    request_validation_exception_handler,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
)
from fastapi.staticfiles import StaticFiles
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.sessions import SessionMiddleware

from app.config import settings
from app.db import create_tables, engine
from app.middleware import (
    SECURITY_HEADERS,
    AuthMiddleware,
    SecurityHeadersMiddleware,
    login_url_for,
)
from app.migrations import (
    drop_invite_codes_table,
    drop_user_profiles,
    drop_users_email_column,
    ensure_app_state_table,
    ensure_chat_sessions_document_id_column,
    ensure_chat_sessions_upload_id_column,
    ensure_criteria_display_alias_column,
    ensure_criteria_file_path_column,
    ensure_criteria_stable_id_column,
    ensure_lessonplan_uploads_fs_id_columns,
    ensure_lessonplan_uploads_table,
    ensure_simulation_tables,
    ensure_users_id_autoincrement,
    ensure_users_lockout_columns,
    ensure_users_session_version_column,
    rename_chat_session_in_service_teacher_label,
)
from app.rate_limit import limiter
from app.templating import templates
from app.utils.gemini_retry import safe_error_text, safe_exc_info
from app.utils.logging import setup_logging

# 로깅 설정
setup_logging(debug=settings.DEBUG)
logger = logging.getLogger(__name__)

# FastAPI 앱 인스턴스
app = FastAPI(
    title="AI-Based Lesson Design Feedback System",
    description="AI기반 수업설계 피드백 시스템",
    version="0.1.0",
    docs_url="/docs" if settings.DEBUG else None,
    redoc_url="/redoc" if settings.DEBUG else None,
    openapi_url="/openapi.json" if settings.DEBUG else None,
)

# Rate limiter (Issue #5: 관리자 로그인 brute-force 방어)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# CORS 미들웨어 (T013)
# 역순 실행: 나중에 추가한 것이 먼저 실행됨
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 전역 인증 미들웨어 (T095)
# SessionMiddleware 이후 실행 (세션 데이터 확인)
app.add_middleware(AuthMiddleware)

# 보안 응답 헤더 (#268, HSTS 는 리버스 프록시 담당)
# AuthMiddleware 바깥에 둬야 인증 리다이렉트(302)에도 헤더가 붙음
app.add_middleware(SecurityHeadersMiddleware)

# 세션 미들웨어 (T012)
# 가장 먼저 실행되어야 함 (세션 데이터 로드)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.SECRET_KEY,
    session_cookie=settings.SESSION_COOKIE_NAME,
    max_age=settings.SESSION_MAX_AGE,
    same_site=settings.SESSION_SAME_SITE,
    https_only=(settings.SESSION_HTTPS_ONLY and not settings.DEBUG),
)

# 정적 파일 및 템플릿 설정 (T016)
# app/static/uploads/·reports/ 는 사용자 산출물이라 인증 라우트로만 제공 (#168)
app.mount(
    "/static/js",
    StaticFiles(directory="app/static/js"),
    name="static",
)
app.mount(
    "/static/css",
    StaticFiles(directory="app/static/css"),
    name="static_css",
)


# Note: /files 정적 마운트 제거 (보안 강화)
# 파일 다운로드는 /docs/{document_id}/download 엔드포인트 사용
# 커스텀 예외 핸들러 (T015)
def _accepts_html(request: Request) -> bool:
    return "text/html" in request.headers.get("accept", "").lower()


def _error_page(request: Request, status_code: int, detail, headers=None):
    return templates.TemplateResponse(
        "error.html",
        {
            "request": request,
            "status_code": status_code,
            "detail": detail,
        },
        status_code=status_code,
        headers=headers,
    )


# 라우트 없음·메서드 불일치는 Starlette 예외라 부모 클래스에 건다 (#444)
@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    """HTTP 예외 핸들러"""
    logger.warning(
        f"HTTP {exc.status_code}: {exc.detail} - " f"Path: {request.url.path}"
    )

    # HTML 요청 여부 확인
    is_html_request = _accepts_html(request)

    # 401 + HTML 요청은 로그인 페이지로 (403은 아래 error.html 안내)
    if exc.status_code == 401 and is_html_request:
        login_url = login_url_for(request.url.path)
        logger.info(f"인증 오류 (401) → {login_url} 리다이렉트")
        return RedirectResponse(url=login_url, status_code=302)

    # API 요청인 경우 JSON 응답
    if request.url.path.startswith("/api") or not is_html_request:
        return await default_http_handler(request, exc)

    # 웹 요청인 경우 HTML 응답 (Starlette 기본 영어 문구만 한국어로, #444)
    detail = exc.detail
    if exc.status_code == 404 and detail == "Not Found":
        detail = "페이지를 찾을 수 없습니다."
    elif exc.status_code == 405 and detail == "Method Not Allowed":
        detail = "잘못된 접근입니다."
    return _error_page(request, exc.status_code, detail, exc.headers)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    request: Request, exc: RequestValidationError
):
    """검증 예외 핸들러 (#444)"""
    if request.url.path.startswith("/api") or not _accepts_html(request):
        return await request_validation_exception_handler(request, exc)
    return _error_page(request, 422, "주소 또는 입력값이 올바르지 않습니다.")


@app.exception_handler(Exception)
async def general_exception_handler(request: Request, exc: Exception):
    """일반 예외 핸들러"""
    # SDK·전송·DB 오류는 종류만 남기고 traceback 을 뺀다 (#494)
    logger.error(
        "처리되지 않은 예외: %s - Path: %s",
        safe_error_text(exc),
        request.url.path,
        exc_info=safe_exc_info(exc),
    )

    # 500 은 사용자 미들웨어 바깥(ServerErrorMiddleware)에서 나가므로
    # 아래 두 응답 모두 보안 헤더를 직접 지정
    # 오류 화면에도 세션 닉네임이 보이므로 저장 금지를 함께 붙인다 (#440)
    headers = {**SECURITY_HEADERS, "Cache-Control": "no-store"}
    # API 요청인 경우 JSON 응답
    if request.url.path.startswith("/api"):
        return JSONResponse(
            status_code=500,
            content={"detail": "내부 서버 오류가 발생했습니다."},
            headers=headers,
        )

    # 웹 요청인 경우 HTML 응답
    return templates.TemplateResponse(
        "error.html",
        {
            "request": request,
            "status_code": 500,
            "detail": "내부 서버 오류가 발생했습니다.",
        },
        status_code=500,
        headers=headers,
    )


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    """사이트 아이콘 (SVG)"""
    return FileResponse("app/static/favicon.svg", media_type="image/svg+xml")


# 라이프사이클 이벤트
async def _drop_legacy_invite_codes_table_if_enabled(db_engine) -> bool:
    """
    명시적 운영 승인 설정이 켜진 경우에만 레거시 invite_codes 테이블을 삭제한다.

    일반 앱 시작은 데이터 보존/롤백 가능성을 위해 파괴적 DDL을 수행하지
    않는다. 물리 삭제가 필요한 환경은 백업/보존 정책 확인 후
    DROP_LEGACY_INVITE_CODES_TABLE=true 로 opt-in 해야 한다.
    """
    if not settings.DROP_LEGACY_INVITE_CODES_TABLE:
        logger.info(
            "invite_codes 테이블 삭제 비활성화: "
            "DROP_LEGACY_INVITE_CODES_TABLE=false"
        )
        return False

    invite_codes_dropped = await drop_invite_codes_table(db_engine)
    if invite_codes_dropped:
        logger.info("invite_codes 테이블이 자동 제거되었습니다.")
    return invite_codes_dropped


_background_tasks: set[asyncio.Task] = set()


async def _run_criteria_reconcile_in_background():
    """Schedule reconcile as a non-blocking task."""
    from app.config import settings
    from app.db import async_session_maker
    from app.repositories.app_state_repository import AppStateRepository
    from app.repositories.criteria_repository import CriteriaRepository
    from app.services.criteria_alias_map_service import (
        CriteriaAliasMapService,
    )
    from app.services.criteria_reconciliation_service import (
        CriteriaReconciliationService,
    )
    from app.services.criteria_vector_service import CriteriaVectorService

    async def _task():
        try:
            async with async_session_maker() as db:
                vector_svc = CriteriaVectorService()
                alias_svc = CriteriaAliasMapService(
                    client=vector_svc.file_search_service.client,
                    store_display_name=settings.FS_RUBRIC_STORE_NAME,
                )
                svc = CriteriaReconciliationService(
                    db=db,
                    vector_service=vector_svc,
                    alias_map_service=alias_svc,
                    criteria_repo=CriteriaRepository(db=db),
                    app_state_repo=AppStateRepository(db=db),
                )
                result = await svc.reconcile()
                await db.commit()
                logger.info(
                    "startup reconcile 결과: ok=%s skipped=%s count=%d err=%s",
                    result.ok,
                    result.skipped,
                    result.count,
                    result.error,
                )
        except Exception as e:
            logger.error(
                "startup reconcile 실패: %s",
                safe_error_text(e),
                exc_info=safe_exc_info(e),
            )

    task = asyncio.create_task(_task())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


@app.on_event("startup")
async def startup_event():
    """애플리케이션 시작 시 실행"""
    logger.info("애플리케이션 시작...")

    # 빈 DB(운영 첫 배포)에도 테이블을 만든다. 기존 테이블은 그대로 (#262)
    await create_tables(engine)

    patched = await ensure_criteria_file_path_column(engine)
    if patched:
        logger.info("criteria.file_path 컬럼이 자동 복구되었습니다.")

    alias_patched = await ensure_criteria_display_alias_column(engine)
    if alias_patched:
        logger.info("criteria.display_alias 컬럼이 자동 추가되었습니다.")

    stable_id_patched = await ensure_criteria_stable_id_column(engine)
    if stable_id_patched:
        logger.info("criteria.stable_id 컬럼이 자동 추가되었습니다.")

    created = await ensure_app_state_table(engine)
    if created:
        logger.info("app_state 테이블이 자동 생성되었습니다.")

    lockout_patched = await ensure_users_lockout_columns(engine)
    if lockout_patched:
        logger.info("users 테이블 lockout 컬럼이 자동 복구되었습니다.")

    profiles_dropped = await drop_user_profiles(engine)
    if profiles_dropped:
        logger.info("user_profiles 테이블이 자동 제거되었습니다.")

    email_dropped = await drop_users_email_column(engine)
    if email_dropped:
        logger.info("users.email 컬럼이 자동 제거되었습니다.")

    # email 제거의 테이블 재구성이 session_version을 빠뜨리므로 그 뒤에 보정
    if await ensure_users_session_version_column(engine):
        logger.info("users.session_version 컬럼 자동 추가")

    # 모델의 열로 표를 다시 만들므로 users 열 보정이 모두 끝난 뒤에 돌린다 (#468)
    if await ensure_users_id_autoincrement(engine):
        logger.info("users.id AUTOINCREMENT 자동 전환")

    uploads_patched = await ensure_lessonplan_uploads_table(engine)
    if uploads_patched:
        logger.info("lessonplan_uploads / analysis_reports.upload_id 자동 적용")

    if await ensure_lessonplan_uploads_fs_id_columns(engine):
        logger.info("lessonplan_uploads.fs_document_id/fs_store_id 자동 추가")

    if await ensure_chat_sessions_document_id_column(engine):
        logger.info("chat_sessions.document_id 컬럼 자동 추가")

    if await ensure_chat_sessions_upload_id_column(engine):
        logger.info("chat_sessions.upload_id 컬럼 자동 추가")

    if await ensure_simulation_tables(engine):
        logger.info("수업 시뮬레이션 테이블 자동 생성")

    renamed = await rename_chat_session_in_service_teacher_label(engine)
    if renamed:
        logger.info(
            "chat_sessions.user_type '현직교사' → '교사' 갱신: %d 행",
            renamed,
        )

    # 초기 관리자 시드: 환경변수 우선, 개발 모드만 기본값 (#264)
    from app.db import seed_initial_admin

    await seed_initial_admin()

    await _drop_legacy_invite_codes_table_if_enabled(engine)

    if settings.CRITERIA_CLOUD_RECONCILE_ENABLED:
        await _run_criteria_reconcile_in_background()


@app.on_event("shutdown")
async def shutdown_event():
    """애플리케이션 종료 시 실행"""
    logger.info("애플리케이션 종료...")


# T120: Health check 엔드포인트
@app.get("/health")
async def health_check():
    """헬스 체크 엔드포인트"""
    return {
        "status": "healthy",
        "version": "0.1.0",
        "debug": settings.DEBUG,
    }


# 라우터 등록
from app.routers import (  # noqa: E402
    auth,
    evaluations,
    lessonplan_analysis,
    qna,
    simulation,
    views,
)
from app.routers.admin import exports as admin_exports  # noqa: E402
from app.routers.admin import router as admin_router  # noqa: E402


# 루트 엔드포인트 - 역할 기반 리다이렉트
@app.get("/", response_class=HTMLResponse)
async def root(request: Request):
    """
    루트 페이지
    - 관리자: /admin/dashboard로 리다이렉트
    - 일반 사용자: /docs로 리다이렉트 (사용자 대시보드)
    - 미인증: /login으로 리다이렉트
    """
    user_id = request.session.get("user_id")
    is_admin = request.session.get("is_admin", False)

    if user_id:
        # 로그인한 경우 - 역할에 따라 리다이렉트
        if is_admin:
            # 관리자 → 관리자 대시보드
            return RedirectResponse(url="/admin/dashboard", status_code=302)
        else:
            # 일반 사용자 → 사용자 대시보드
            return RedirectResponse(url="/dashboard", status_code=302)
    else:
        # 미인증 → 로그인 페이지
        return RedirectResponse(url="/login", status_code=302)


# 라우터 등록
app.include_router(auth.router, tags=["인증"])
app.include_router(qna.router)
app.include_router(evaluations.router)
app.include_router(lessonplan_analysis.router)
app.include_router(views.router)
app.include_router(admin_router)
app.include_router(admin_exports.router)
app.include_router(simulation.router)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=8000,
        reload=settings.DEBUG,
    )
