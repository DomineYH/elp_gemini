"""#494: except 블록에서 잡은 예외의 원문이 로그·응답·예외 글로 나가는 자리를 허용 목록으로 묶는다.

새 자리가 생기면 실패한다: safe_error_text / safe_exc_info (app/utils/gemini_retry.py)를
쓰거나, 원문이 올 수 없는 자리면 ALLOWED 에 이유와 함께 더한다.
ALLOWED 에 있는데 더는 걸리지 않는 항목이 있어도 실패한다: 그 항목을 지운다.
"""

import ast
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"

# 이 함수의 인자로 들어간 예외는 원문이 나가지 않는다
SAFE_FUNCS = {
    "safe_error_text",
    "safe_exc_info",
    "isinstance",
    "type",
    "is_transient_lookup_error",
    "_gemini_busy_http",  # routers/qna.py: 종류만 보고 고정 문구를 만든다 (#496)
}
LOG_METHODS = {
    "debug",
    "info",
    "warning",
    "error",
    "critical",
    "exception",
    "log",
}
LOG_FUNCS = {"log_auth_event", "log_security_event", "print"}
# 앱이 만든 종류만 잡는 처리기는 보지 않는다
APP_MADE = {
    "SimulationError",
    "HTTPException",
    "AliasMapParseError",
    "RubricStoreNotFound",
    "QnAIndexMissing",
    "GeminiQuotaExhausted",
    "GeminiServerOverloaded",
    "LookupError",
    "PermissionError",
    "StoreCleanupError",
    "ValidationError",
    "TimeoutError",
    "IntegrityError",
}

DB_ONLY = "DB 오류뿐: 값은 hide_parameters 로 빠지고 SQL·traceback 은 남긴다 (#494 결정 1)"
APP_TEXT = "앱이 만든 글(ValueError)만 온다"
FILE_IO = "파일 오류뿐"
PARSING = "파싱 오류뿐"
UNUSED = "app 이 쓰지 않는 모듈: #494 PR 3 에서 지운다"

# (파일, 함수) -> 이유
ALLOWED = {
    ("app/db.py", "seed_initial_admin"): APP_TEXT,
    (
        "app/middleware/auth_middleware.py",
        "AuthMiddleware._validate_session_in_db",
    ): DB_ONLY,
    ("app/routers/admin/account.py", "change_own_password"): APP_TEXT,
    (
        "app/routers/admin/criteria.py",
        "upload_criteria",
    ): "_failure_detail 이 safe_error_text 를 쓴다 (#485). 임시 파일 삭제는 파일 오류뿐",
    ("app/routers/admin/prompts.py", "create_prompt"): APP_TEXT
    + ", "
    + FILE_IO,
    ("app/routers/admin/prompts.py", "update_prompt"): APP_TEXT
    + ", "
    + FILE_IO,
    (
        "app/routers/admin/prompts.py",
        "delete_prompt_api",
    ): APP_TEXT
    + ", "
    + FILE_IO,
    ("app/routers/admin/qna_logs.py", "get_qna_logs"): DB_ONLY,
    ("app/routers/admin/users.py", "get_user_stats"): DB_ONLY,
    ("app/routers/admin/users.py", "get_user_sessions"): DB_ONLY,
    ("app/routers/admin/users.py", "get_user_accounts"): DB_ONLY,
    ("app/routers/admin/users.py", "get_session_detail"): DB_ONLY,
    (
        "app/routers/admin/users.py",
        "change_regular_user_password",
    ): DB_ONLY
    + ". "
    + APP_TEXT,
    ("app/routers/admin/users.py", "bulk_delete_user_sessions"): APP_TEXT,
    ("app/routers/admin/users.py", "bulk_delete_user_reports"): APP_TEXT,
    ("app/routers/auth.py", "login_user"): DB_ONLY,
    ("app/routers/auth.py", "register_user"): DB_ONLY + ". " + APP_TEXT,
    ("app/routers/auth.py", "login_admin"): DB_ONLY,
    (
        "app/services/admin_deletion_service.py",
        "AdminDeletionService._remove_report_md_files",
    ): FILE_IO,
    (
        "app/services/admin_deletion_service.py",
        "AdminDeletionService._unlink_files",
    ): FILE_IO,
    (
        "app/services/admin_deletion_service.py",
        "AdminDeletionService._remove_unreferenced_lessonplans",
    ): FILE_IO,
    (
        "app/services/admin_deletion_service.py",
        "AdminDeletionService._remove_user_upload_files",
    ): FILE_IO,
    (
        "app/services/analysis_storage_service.py",
        "AnalysisStorageService._ensure_directory_exists",
    ): FILE_IO,
    (
        "app/services/analysis_storage_service.py",
        "AnalysisStorageService.save_analysis",
    ): FILE_IO,
    (
        "app/services/analysis_storage_service.py",
        "AnalysisStorageService.get_analysis",
    ): FILE_IO,
    (
        "app/services/analysis_storage_service.py",
        "AnalysisStorageService.list_analyses",
    ): FILE_IO,
    (
        "app/services/analysis_storage_service.py",
        "AnalysisStorageService.delete_analysis",
    ): FILE_IO,
    (
        "app/services/analysis_storage_service.py",
        "AnalysisStorageService.get_storage_stats",
    ): FILE_IO,
    (
        "app/services/criteria_alias_map_service.py",
        "CriteriaAliasMapService.fetch",
    ): "alias_map 문서 "
    + PARSING
    + " (#485 에서 그대로 둠)",
    (
        "app/services/eval_prompt_builder.py",
        "EvaluationPromptBuilder.parse_evaluation_response",
    ): PARSING,
    (
        "app/services/file_search_service.py",
        "FileSearchService._extract_citations",
    ): PARSING,
    (
        "app/services/file_storage_service.py",
        "FileStorageService.save_file",
    ): UNUSED,
    (
        "app/services/file_storage_service.py",
        "FileStorageService.delete_file",
    ): UNUSED,
    (
        "app/services/file_validator.py",
        "FileValidator.validate_file",
    ): "PDF "
    + PARSING
    + "(pypdf), "
    + FILE_IO,
    (
        "app/services/lessonplan_analysis_service.py",
        "LessonPlanAnalysisService._post_process_report",
    ): PARSING,
    (
        "app/services/lessonplan_analysis_service.py",
        "LessonPlanAnalysisService._extract_citations",
    ): PARSING,
    (
        "app/services/lessonplan_storage_service.py",
        "LessonPlanStorageService._ensure_directory_exists",
    ): UNUSED,
    (
        "app/services/lessonplan_storage_service.py",
        "LessonPlanStorageService.save_lessonplan",
    ): UNUSED,
    (
        "app/services/lessonplan_storage_service.py",
        "LessonPlanStorageService.list_lessonplans",
    ): UNUSED,
    (
        "app/services/lessonplan_storage_service.py",
        "LessonPlanStorageService.delete_lessonplan",
    ): UNUSED,
    (
        "app/services/lessonplan_storage_service.py",
        "LessonPlanStorageService.get_storage_stats",
    ): UNUSED,
    (
        "app/services/lessonplan_vector_service.py",
        "LessonPlanVectorService.upload_temporary",
    ): UNUSED,
    (
        "app/services/lessonplan_vector_service.py",
        "LessonPlanVectorService.delete_on_logout",
    ): UNUSED,
    (
        "app/services/lessonplan_vector_service.py",
        "LessonPlanVectorService.delete_on_session_close",
    ): UNUSED,
    (
        "app/services/lessonplan_vector_service.py",
        "LessonPlanVectorService.delete_user_documents",
    ): UNUSED,
    (
        "app/services/lessonplan_vector_service.py",
        "LessonPlanVectorService._delete_user_store",
    ): UNUSED,
    (
        "app/services/lessonplan_vector_service.py",
        "LessonPlanVectorService._delete_store",
    ): UNUSED,
    (
        "app/services/lessonplan_vector_service.py",
        "LessonPlanVectorService.cleanup_expired_sessions",
    ): UNUSED,
    (
        "app/services/lessonplan_vector_service.py",
        "LessonPlanVectorService.list_user_documents",
    ): UNUSED,
    (
        "app/services/prompt_loader_service.py",
        "PromptLoaderService._load_prompts",
    ): FILE_IO,
    (
        "app/services/qna_service.py",
        "QnAService._extract_citations",
    ): PARSING,
    (
        "app/services/qna_service.py",
        "QnAService._extend_citations",
    ): PARSING,
    (
        "app/services/report_storage_service.py",
        "ReportStorageService._ensure_directory_exists",
    ): FILE_IO,
    (
        "app/services/report_storage_service.py",
        "ReportStorageService.save_report",
    ): FILE_IO,
    (
        "app/services/report_storage_service.py",
        "ReportStorageService.list_reports",
    ): FILE_IO,
    (
        "app/services/report_storage_service.py",
        "ReportStorageService.delete_report",
    ): FILE_IO,
    (
        "app/services/report_storage_service.py",
        "ReportStorageService.get_storage_stats",
    ): FILE_IO,
}


def _name(node: ast.AST) -> str:
    return (
        node.attr
        if isinstance(node, ast.Attribute)
        else getattr(node, "id", "")
    )


def _is_log_call(call: ast.Call) -> bool:
    func = call.func
    return (
        isinstance(func, ast.Attribute) and func.attr in LOG_METHODS
    ) or _name(func) in LOG_FUNCS


class _Scan(ast.NodeVisitor):
    """한 파일에서 규칙에 걸리는 (줄, 함수) 를 모은다."""

    def __init__(self) -> None:
        self.scope: list[str] = []
        self.hits: list[tuple[int, str]] = []
        self.outer: set[str] = set()  # 바깥 처리기에서 잡은 예외 이름 (#494)

    def visit_FunctionDef(self, node) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_AsyncFunctionDef = visit_ClassDef = visit_FunctionDef  # noqa: N815

    def visit_ExceptHandler(self, handler: ast.ExceptHandler) -> None:
        kinds = handler.type
        caught = {
            _name(kind)
            for kind in (
                kinds.elts if isinstance(kinds, ast.Tuple) else [kinds]
            )
            if kind is not None
        }
        app_made = bool(caught and caught <= APP_MADE)
        # 같은 이름으로 다시 잡으면 바깥 예외는 가려진다 (#494)
        outer = self.outer - {handler.name}
        names = (
            outer if app_made or not handler.name else outer | {handler.name}
        )
        if not app_made or outer:
            for stmt in handler.body:
                self._walk(stmt, [], names)
        saved, self.outer = self.outer, names
        self.generic_visit(handler)  # 안쪽 처리기는 따로 본다
        self.outer = saved

    def _walk(
        self, node: ast.AST, parents: list[ast.AST], exc: set[str]
    ) -> None:
        if isinstance(node, ast.ExceptHandler):
            return
        calls = [p for p in parents if isinstance(p, ast.Call)]
        if isinstance(node, ast.Call) and _is_log_call(node):
            # traceback 은 원문을 그린다: exc_info 는 safe_exc_info(...) 나 False 만
            for kw in node.keywords:
                value = kw.value
                if kw.arg == "exc_info" and not (
                    isinstance(value, ast.Call)
                    and _name(value.func) == "safe_exc_info"
                    or isinstance(value, ast.Constant)
                    and value.value in (False, None)
                ):
                    self._hit(node)
            if _name(node.func) == "exception":
                self._hit(node)
        if (
            isinstance(node, ast.Name)
            and node.id in exc
            and isinstance(node.ctx, ast.Load)
            and not any(_name(c.func) in SAFE_FUNCS for c in calls)
            and not isinstance(parents[-1], ast.Attribute)  # 속성 읽기
            and not isinstance(
                parents[-1], ast.Raise
            )  # raise e, raise … from e
        ):
            chain = [*parents, node]
            raises = [
                i for i, p in enumerate(parents) if isinstance(p, ast.Raise)
            ]
            in_cause = any(chain[i + 1] is parents[i].cause for i in raises)
            if not in_cause and (
                raises  # raise 의 인자
                or any(_is_log_call(c) for c in calls)
                or any(
                    isinstance(p, ast.keyword) and p.arg == "detail"
                    for p in parents
                )
                or any(_name(c.func) in {"str", "repr"} for c in calls)
                or any(isinstance(p, ast.JoinedStr) for p in parents)
            ):
                self._hit(node)
        for child in ast.iter_child_nodes(node):
            self._walk(child, [*parents, node], exc)

    def _hit(self, node: ast.AST) -> None:
        self.hits.append((node.lineno, ".".join(self.scope) or "<module>"))


def _scan_source(source: str) -> list[tuple[int, str]]:
    scan = _Scan()
    scan.visit(ast.parse(source))
    return sorted(set(scan.hits))


def _scan_app() -> dict[tuple[str, str], list[int]]:
    found: dict[tuple[str, str], list[int]] = {}
    for path in sorted(APP.rglob("*.py")):
        rel = path.relative_to(APP.parent).as_posix()
        for line, func in _scan_source(path.read_text(encoding="utf-8")):
            found.setdefault((rel, func), []).append(line)
    return found


def test_no_new_raw_error_text_site():
    found = _scan_app()
    new = {
        f"{file}:{lines} {func}"
        for (file, func), lines in found.items()
        if (file, func) not in ALLOWED
    }
    assert not new, (
        "잡은 예외의 원문이 로그·응답·예외 글로 나갈 수 있다. "
        "safe_error_text / safe_exc_info 를 쓰거나 ALLOWED 에 이유와 함께 더한다: "
        f"{sorted(new)}"
    )


def test_allowlist_has_no_stale_entry():
    stale = sorted(set(ALLOWED) - set(_scan_app()))
    assert not stale, f"더는 걸리지 않는다. ALLOWED 에서 지운다: {stale}"


_FLAGGED = """
def f():
    try:
        pass
    except Exception as e:
        logger.error(f"실패: {e}")
        logger.error("실패: %s", e)
        logger.error("실패", exc_info=True)
        logger.exception("실패")
        raise HTTPException(status_code=500, detail=str(e))
    except ValueError as e:
        raise RuntimeError(e)
    except OSError as e:
        reason = repr(e)
"""

_CLEAN = """
def f():
    try:
        pass
    except Exception as e:
        logger.error("실패: %s", safe_error_text(e), exc_info=safe_exc_info(e))
        logger.error("실패: %s", type(e).__name__, exc_info=False)
        if isinstance(e, KeyError) and e.args:
            raise
        raise RuntimeError("실패") from e
    except QnAIndexMissing as e:
        raise HTTPException(status_code=404, detail=str(e))
    except (LookupError, PermissionError) as e:
        logger.warning(f"거부: {e}")
"""


def test_rule_flags_each_shape_and_skips_safe_ones():
    assert [line for line, _ in _scan_source(_FLAGGED)] == [
        6,
        7,
        8,
        9,
        10,
        12,
        14,
    ]
    assert _scan_source(_CLEAN) == []


_NESTED = """
def f():
    try:
        pass
    except Exception as e:
        try:
            pass
        except Exception as cleanup_error:
            logger.warning("원래 질문 실패: %s", e)
            logger.warning("원래 질문 실패: %s", safe_error_text(e))
        except QnAIndexMissing:
            logger.warning("원래 질문 실패: %s", e)
        except ValueError as e:
            logger.warning("안쪽: %s", safe_error_text(e))
        except HTTPException as e:
            logger.warning("앱 글: %s", e)
"""


def test_rule_sees_outer_exception_inside_nested_handler():
    # 안쪽 처리기 안에서도 가려지지 않은 바깥 예외의 원문 사용을 잡는다 (#494)
    assert [line for line, _ in _scan_source(_NESTED)] == [9, 12]
