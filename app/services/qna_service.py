"""
QnA 서비스
Gemini API를 사용한 질문답변 처리 (FileSearch RAG)
세션 기반 대화 관리 및 ChatMessage 저장
"""

import asyncio
import logging
import re
import time
from typing import Any, List, Optional

from google import genai
from google.genai import types
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.chat_messages import ChatMessage, MessageRole
from app.models.chat_sessions import ChatSession
from app.models.lessonplan_uploads import LessonPlanUpload
from app.repositories.app_state_repository import (
    KEY_SYNC_ERROR,
    KEY_SYNC_STATE,
    SYNC_STATE_NEEDS_RESYNC,
)
from app.services.file_search_service import FileSearchService
from app.services.lessonplan_analysis_service import (
    _LESSONPLAN_RETRIEVE_QUERY,
)
from app.services.prompt_loader_service import PromptLoaderService
from app.services.simulation import lessonplan_source
from app.utils.gemini_retry import (
    is_transient_lookup_error,
    retry_on_resource_exhausted,
    safe_error_text,
    safe_exc_info,
)

logger = logging.getLogger(__name__)


def _chunk_titles(citations: Any) -> list:
    """로그용: citations의 grounding_chunks 출처 제목 목록."""
    if not isinstance(citations, dict):
        return []
    return [
        (chunk.get("retrieved_context") or {}).get("title")
        for chunk in citations.get("grounding_chunks") or []
        if isinstance(chunk, dict)
    ]


async def _mark_criteria_filter_needs_resync(
    app_state_repo: Any, exc: Exception
) -> None:
    try:
        await app_state_repo.set(KEY_SYNC_STATE, SYNC_STATE_NEEDS_RESYNC)
        await app_state_repo.set(KEY_SYNC_ERROR, safe_error_text(exc))
    except Exception as e:
        logger.warning(
            "평가기준 동기화 필요 상태 표시 실패: %s",
            safe_error_text(e),
            exc_info=safe_exc_info(e),
        )


# 답변에 새어 나온 File Search 내부 식별자 (#174)
_STORE_PATH_RE = re.compile(r"fileSearchStores/[A-Za-z0-9_\-./]+")
# 한글 조사가 바로 붙으므로 \b 대신 ASCII 경계를 쓴다
_USER_STORE_RE = re.compile(
    r"(?<![A-Za-z0-9])user[-_]?\d*[-_]?store(?:-[a-z0-9]+)?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_RUBRIC_STORE_RE = re.compile(
    r"(?<![A-Za-z0-9])rubric[-_]?store(?:-[a-z0-9]+)?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_INTERNAL_ID_RE = re.compile(
    "|".join(
        p.pattern for p in (_STORE_PATH_RE, _USER_STORE_RE, _RUBRIC_STORE_RE)
    ),
    re.IGNORECASE,
)
_PAREN_INTERNAL_ID_RE = re.compile(
    r"\s*[(\[]\s*(?:" + _INTERNAL_ID_RE.pattern + r")\s*[)\]]",
    re.IGNORECASE,
)


def strip_internal_store_ids(text: Optional[str]) -> Optional[str]:
    """
    답변에서 File Search 스토어·문서 이름을 지운다 (#174).

    괄호 속 식별자는 괄호째 지우고, 본문 속 식별자는 역할 이름으로 바꾼다.
    """
    if not text:
        return text
    text = _PAREN_INTERNAL_ID_RE.sub("", text)
    text = _STORE_PATH_RE.sub("업로드 문서", text)
    text = _RUBRIC_STORE_RE.sub("평가기준 문서", text)
    return _USER_STORE_RE.sub("업로드하신 지도안", text)


# 저장·응답 citations에서 지우는 내부 경로 키 (#206)
_INTERNAL_CITATION_KEYS = {"uri", "document_name", "file_path"}


def _drop_internal_keys(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _drop_internal_keys(item)
            for key, item in value.items()
            if key not in _INTERNAL_CITATION_KEYS
        }
    if isinstance(value, list):
        return [_drop_internal_keys(item) for item in value]
    return value


# 저장 citations 의 표시: 저장된 지도안 PDF 전문을 넣어 답했다 (#534)
_PDF_TEXT_KEY = "lesson_plan_pdf_text"


def citation_source_titles(
    citations: Any, document_title: Optional[str]
) -> list[str]:
    """
    답변 출처 제목: 평가기준 표시명 + 지도안 제목 (#206).

    grounding title은 ASCII화된 업로드 이름이라 쓰지 않는다.
    """
    if not isinstance(citations, dict):
        return []
    titles = [
        c.get("title")
        for c in citations.get("criteria") or []
        if isinstance(c, dict)
    ]
    documents = citations.get("documents")
    # PDF 전문으로 답한 평가성 답변은 청크가 없어도 지도안이 근거다 (#534)
    if citations.get(_PDF_TEXT_KEY) or (
        isinstance(documents, dict) and documents.get("grounding_chunks")
    ):
        titles.append(document_title)
    return list(dict.fromkeys(t for t in titles if isinstance(t, str) and t))


class QnAIndexMissing(ValueError):
    pass


_INDEX_MISSING_MESSAGE = (
    "지도안 검색 색인이 없습니다. 지도안을 다시 업로드한 뒤 질문해 주세요."
)


async def require_indexed_upload(
    db: AsyncSession, user_id: int
) -> LessonPlanUpload:
    """최신 업로드 행에 문서·스토어 id 가 있어야 그 스토어를 검색한다 (#468, #470)."""
    result = await db.execute(
        select(LessonPlanUpload)
        .where(LessonPlanUpload.user_id == user_id)
        .order_by(
            LessonPlanUpload.created_at.desc(), LessonPlanUpload.id.desc()
        )
        .limit(1)
        # 같은 세션에 잡혀 있던 행도 지금 열 값으로 다시 읽는다
        .execution_options(populate_existing=True)
    )
    upload = result.scalar_one_or_none()
    if upload is None or not upload.fs_document_id or not upload.fs_store_id:
        raise QnAIndexMissing(_INDEX_MISSING_MESSAGE)
    return upload


class QnAService:
    """QnA 서비스 클래스 (세션 기반 FileSearch RAG)"""

    def __init__(self, db: AsyncSession):
        self.db = db
        self.qna_model_name = settings.GEMINI_QNA_MODEL
        self.client = genai.Client(
            api_key=settings.GOOGLE_API_KEY,
            http_options=types.HttpOptions(
                api_version="v1beta",
                timeout=settings.GEMINI_HTTP_TIMEOUT_MS,
            ),
        )
        self.prompt_loader = PromptLoaderService()
        self.file_search_service = FileSearchService()

    async def ask_question(
        self,
        session_id: int,
        question: str,
        user_id: int,
        username: str,
    ) -> dict[str, Any]:
        """
        세션 기반 질문답변 (FileSearch RAG)

        Args:
            session_id: 채팅 세션 ID
            question: 질문
            user_id: 사용자 ID
            username: 사용자 이름 (로깅용)

        Returns:
            답변 및 메타데이터 (citations 포함)
        """
        start_time = time.time()

        try:
            # 세션 존재 확인
            session = await self._get_session(session_id, user_id)
            if not session:
                raise ValueError(f"세션을 찾을 수 없습니다: {session_id}")
            upload = await require_indexed_upload(self.db, user_id)
            # 사용자 스토어는 업로드 행의 id 로만 쓴다. 이름으로 찾거나 만들지 않는다 (#470)
            user_store_id = upload.fs_store_id
            if not await asyncio.to_thread(
                self.file_search_service.store_exists, user_store_id
            ):
                # 클라우드에서 지워진 스토어다. 빈 스토어를 만들지 않는다
                raise QnAIndexMissing(_INDEX_MISSING_MESSAGE)

            # QnA 시스템 프롬프트 로드
            system_prompt = self.prompt_loader.get_prompt("qna")
            if not system_prompt:
                raise ValueError("QnA 프롬프트를 찾을 수 없습니다")

            # 대화 히스토리 가져오기
            conversation_history = await self.get_conversation_history(
                session_id, limit=5
            )

            # 평가기준 동기화 상태 확인 (#469). 사전 검색은 하지 않는다 (#527)
            from app.repositories.app_state_repository import AppStateRepository
            from app.services.criteria_context_service import (
                criteria_candidates,
                criteria_for_chunk_titles,
                criteria_sync_notice,
            )

            app_state_repo = AppStateRepository(db=self.db)

            criteria_metadata = []
            criteria_notice = None
            try:
                criteria_notice = await criteria_sync_notice(app_state_repo)
            except Exception as e:
                logger.warning(
                    "평가기준 동기화 상태 확인 중 오류 (무시): %s",
                    safe_error_text(e),
                )

            # 질문 유형 분석 및 메타데이터 필터 결정
            from app.services.question_analyzer import QuestionAnalyzer

            analyzer = QuestionAnalyzer()
            question_analysis = analyzer.analyze_question(question)
            metadata_filter = question_analysis["metadata_filter"]
            is_evaluation = question_analysis["question_type"] == "evaluation"

            active_rubric_filter = None
            rubric_candidates = []
            if is_evaluation and not criteria_notice:
                from app.services.criteria_vector_service import (
                    CriteriaVectorService,
                )

                try:
                    active_rubric_filter = (
                        await CriteriaVectorService.active_stable_id_filter(
                            client=self.client,
                            store_display_name=settings.FS_RUBRIC_STORE_NAME,
                        )
                    )
                except Exception as e:
                    # 일시 오류는 이번 요청만 실패시키고 전역 상태는 그대로 둔다 (#465)
                    if is_transient_lookup_error(e):
                        raise
                    logger.warning(
                        "활성 평가기준 필터 조회 실패 (무시): %s",
                        safe_error_text(e),
                        exc_info=safe_exc_info(e),
                    )
                    criteria_notice = "평가기준 동기화가 필요합니다."
                    await _mark_criteria_filter_needs_resync(app_state_repo, e)
                if not criteria_notice and not active_rubric_filter:
                    criteria_notice = "활성 평가기준이 없습니다."
                if active_rubric_filter:
                    # 출처 후보는 2패스 전에 읽어 둔다: 응답 뒤 삭제·이름 변경이 출처를 바꾸지 않게 (#527)
                    rubric_candidates = await criteria_candidates(
                        self.db,
                        CriteriaVectorService.stable_ids_in_filter(
                            active_rubric_filter
                        ),
                    )

            logger.info(
                f"질문 분석 완료\n"
                f"  - 질문 유형: {question_analysis['question_type']}\n"
                f"  - 평가 요청 여부: {is_evaluation}\n"
                f"  - 메타데이터 필터: {metadata_filter if metadata_filter else '없음 (모든 스토어 검색)'}"
            )

            # Store ID 결정
            try:
                if criteria_notice or not is_evaluation:
                    rubric_store_id = None
                    store_ids = [user_store_id]
                    if criteria_notice:
                        logger.info(
                            "평가기준 사용 불가: 사용자 Store만 조회: %s",
                            store_ids,
                        )
                    else:
                        logger.info(
                            "일반 질문: 사용자 Store만 조회: %s",
                            store_ids,
                        )
                else:
                    rubric_store_id = await asyncio.to_thread(
                        self.file_search_service.get_rubric_store_id
                    )
                    store_ids = [user_store_id, rubric_store_id]
                    logger.info(f"🎯 Store 조회 완료: {store_ids}")

            except ValueError as e:
                logger.error("❌ Store 조회 실패: %s", safe_error_text(e))
                raise Exception(
                    "문서 스토어를 찾을 수 없습니다. " "관리자에게 문의하세요."
                )
            except Exception as e:
                logger.error("❌ 예상치 못한 오류: %s", safe_error_text(e))
                raise

            # Store 역할 명시 프롬프트 구성
            # 스토어 이름은 모델이 답변에 그대로 인용하므로 넣지 않는다 (#174)
            if is_evaluation and not criteria_notice:
                # 평가 요청: 평가기준 문서는 참고 자료, 지도안은 평가 대상
                store_role_prompt = (
                    "\n\n**평가기준 문서를 참고하여 사용자가 업로드한 "
                    "수업 지도안에 대해서 답해주세요.**\n\n"
                    "**중요 지시사항:**\n"
                    "- 평가기준 문서의 자료는 **답변 생성의 참고 자료**로만 "
                    "사용하세요.\n"
                    "- 사용자가 업로드한 수업 지도안만 "
                    "**질의 응답 대상**입니다.\n"
                    "- 답변 근거는 반드시 지도안에서 찾으세요. 지도안의 "
                    "표·평가 계획·활동 등을 먼저 검색하고, 찾지 못했을 때만 "
                    "지도안에 없다고 답하세요.\n"
                    "- File Search 스토어·문서 이름 등 내부 식별자는 답변에 "
                    "쓰지 마세요.\n"
                )
            else:
                # 일반 질문: 사용자 문서만 검색
                store_role_prompt = (
                    "\n\n**중요 지시사항:**\n"
                    "- 사용자가 업로드한 수업 지도안을 기반으로 답변하세요.\n"
                    "- File Search 스토어·문서 이름 등 내부 식별자는 답변에 "
                    "쓰지 마세요.\n"
                )

            # 대화 히스토리 구성
            history_context = ""
            if conversation_history:
                history_context = "\n\n**이전 대화:**\n"
                for conv in conversation_history:
                    past = strip_internal_store_ids(conv.get("answer", ""))
                    history_context += (
                        f"Q: {conv.get('question', '')}\nA: {past}\n"
                    )

            # Contents 구성: Store 역할 명시 + 평가기준 안내 + 히스토리 + 질문
            notice_text = f"\n\n[{criteria_notice}]" if criteria_notice else ""
            contents = (
                f"{store_role_prompt}"
                f"{notice_text}"
                f"{history_context}"
                f"\n\n**질문:** {question}"
            )

            # FileSearch 도구와 함께 질문 전송
            logger.info(
                f"QnA FileSearch 호출\n"
                f"  - session_id: {session_id}\n"
                f"  - user_id: {user_id}\n"
                f"  - username: {username}\n"
                f"  - User Store: {user_store_id}\n"
                f"  - Rubric Store: {rubric_store_id}\n"
                f"  - 평가 요청: {is_evaluation}\n"
                f"  - 메타데이터 필터: {active_rubric_filter or metadata_filter or '미적용'}"
            )

            # FileSearch 설정 구성
            user_file_search_config = {
                "file_search_store_names": [user_store_id]
            }
            if metadata_filter and not is_evaluation:
                user_file_search_config["metadata_filter"] = metadata_filter

            user_tool = types.Tool(
                file_search=types.FileSearch(**user_file_search_config)
            )
            file_search_tools = [user_tool]
            # 평가성 질문은 분석 경로(#518)처럼 저장된 PDF 전문을 넣고 평가기준
            # 도구만 준다. PDF 를 못 읽을 때만 1패스로 지도안을 검색한다 (#534).
            # 이중 도구는 모델이 rubric만 검색해 지도안 청크를 놓친다 (#199)
            lesson_text, pass1_citations, from_pdf = "", None, False
            two_pass = bool(
                is_evaluation and active_rubric_filter and rubric_store_id
            )
            if two_pass:
                rubric_tool = types.Tool(
                    file_search=types.FileSearch(
                        file_search_store_names=[rubric_store_id],
                        metadata_filter=active_rubric_filter,
                    )
                )
                pdf_text = ""
                try:
                    pdf_text = await asyncio.to_thread(
                        lessonplan_source.extract_text, upload
                    )
                except Exception as e:
                    # 잘리거나 읽을 수 없는 PDF 는 파일 없음처럼 1패스로 간다
                    logger.warning(
                        "QnA 지도안 PDF 읽기 실패: %s", type(e).__name__
                    )
                logger.info("QnA 지도안 PDF 텍스트 chars=%d", len(pdf_text))
                from_pdf = bool(pdf_text.strip())
                if from_pdf:
                    lesson_text = pdf_text
                else:
                    try:
                        pass1 = await asyncio.to_thread(
                            retry_on_resource_exhausted()(
                                self.client.models.generate_content
                            ),
                            model=self.qna_model_name,
                            contents=_LESSONPLAN_RETRIEVE_QUERY,
                            config=types.GenerateContentConfig(
                                tools=[user_tool],
                                temperature=0.2,
                            ),
                        )
                        lesson_text = (pass1.text or "").strip()
                        if (
                            pass1.candidates
                            and pass1.candidates[0].grounding_metadata
                        ):
                            pass1_citations = self._extract_citations(
                                pass1.candidates[0].grounding_metadata
                            )
                        logger.info(
                            "QnA 1패스 지도안 원문 %d자: %.300s",
                            len(lesson_text),
                            lesson_text,
                        )
                        logger.info(
                            "QnA 1패스 grounding titles: %s",
                            _chunk_titles(pass1_citations),
                        )
                    except Exception as e:
                        logger.warning(
                            "QnA 1패스 실패, 사용자 스토어 도구만으로 답한다: %s",
                            safe_error_text(e),
                            exc_info=safe_exc_info(e),
                        )
                if lesson_text:
                    contents += (
                        "\n\n**질의 대상 수업 지도안 원문 "
                        "(답변 근거는 반드시 여기서 찾으세요):**"
                        f"\n---\n{lesson_text}\n---"
                    )
                    file_search_tools = [rubric_tool]
                # 원문이 없으면 사용자 스토어 도구만 남는다 (#534)

            response = await asyncio.to_thread(
                retry_on_resource_exhausted()(
                    self.client.models.generate_content
                ),
                model=self.qna_model_name,
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=system_prompt,  # 시스템 프롬프트를 별도로 분리
                    tools=file_search_tools,
                    temperature=settings.QNA_TEMPERATURE,
                ),
            )

            answer = strip_internal_store_ids(response.text)

            # Citation 정보 추출
            citations = None
            sources_count = 0

            if (
                response.candidates
                and response.candidates[0].grounding_metadata
            ):
                grounding = response.candidates[0].grounding_metadata
                citations = self._extract_citations(grounding)

            if two_pass:
                pass2_titles = _chunk_titles(citations)
                usage = getattr(response, "usage_metadata", None)
                logger.info(
                    "QnA 2패스 grounding titles: %s grounding_chunks=%d "
                    "tool_tokens=%s",
                    pass2_titles,
                    len(pass2_titles),
                    getattr(usage, "tool_use_prompt_token_count", None),
                )
                # 평가기준 도구만 준 호출의 청크만 평가기준 것이다 (#527).
                # 원문 없이 사용자 스토어 도구로 답한 호출은 평가기준을 내지 않는다
                if lesson_text and pass2_titles:
                    criteria_metadata = criteria_for_chunk_titles(
                        rubric_candidates, pass2_titles
                    )
            # 1패스 청크는 뒤에 붙인다: 앞에 넣으면 grounding_supports
            # 의 chunk 인덱스가 어긋난다
            pass1_chunks = (pass1_citations or {}).get("grounding_chunks")
            if pass1_chunks:
                citations = citations if isinstance(citations, dict) else {}
                chunks = list(citations.get("grounding_chunks") or [])
                citations["grounding_chunks"] = chunks + pass1_chunks

            if citations:
                if (
                    isinstance(citations, dict)
                    and "grounding_chunks" in citations
                ):
                    sources_count = len(citations.get("grounding_chunks", []))
                elif isinstance(citations, dict):
                    sources_count = len(citations)
                else:
                    sources_count = 1 if citations else 0

                logger.info(f"검색된 Citations: {sources_count}개")

            citations = _drop_internal_keys(citations)
            # Citations에 평가기준 출처 추가
            extended_citations = self._extend_citations(
                citations, criteria_metadata
            )
            if from_pdf:
                extended_citations[_PDF_TEXT_KEY] = True

            latency_ms = int((time.time() - start_time) * 1000)

            # 질문과 답변을 ChatMessage로 저장
            await self._save_messages(
                session_id=session_id,
                question=question,
                answer=answer,
                model_name=self.qna_model_name,
                citations=extended_citations,
                used_criteria_ids=[c["id"] for c in criteria_metadata],
            )

            logger.info(
                f"QnA 완료: session={session_id}, "
                f"latency={latency_ms}ms, sources={sources_count}"
            )

            return {
                "question": question,
                "answer": answer,
                "latency_ms": latency_ms,
                "citations": citations,
                # 테스트 대역 세션에는 title이 없을 수 있다
                "sources": citation_source_titles(
                    extended_citations, getattr(session, "title", None)
                ),
                # 일반 질문에는 평가기준 안내를 싣지 않는다 (#469)
                "criteria_notice": criteria_notice if is_evaluation else None,
                "grounding_metadata": {
                    "search_performed": bool(citations),
                    "sources_count": sources_count,
                },
            }

        except QnAIndexMissing:
            # 정상 거부(404)다. 기록은 라우터가 WARNING 으로 한다 (#488)
            raise
        except Exception as e:
            logger.error("QnA 처리 실패: %s", safe_error_text(e))
            raise

    def _extract_citations(self, grounding_metadata: Any) -> Optional[dict]:
        """
        Citation 정보 추출

        Args:
            grounding_metadata: Grounding 메타데이터

        Returns:
            직렬화된 Citation 딕셔너리
        """
        try:

            def to_serializable(obj):
                if hasattr(obj, "to_dict"):
                    return obj.to_dict()
                elif hasattr(obj, "__dict__"):
                    result = {}
                    for key, value in vars(obj).items():
                        if isinstance(value, list):
                            result[key] = [
                                to_serializable(item) for item in value
                            ]
                        elif hasattr(value, "__dict__") or hasattr(
                            value, "to_dict"
                        ):
                            result[key] = to_serializable(value)
                        else:
                            result[key] = value
                    return result
                else:
                    return str(obj)

            return to_serializable(grounding_metadata)
        except Exception as e:
            logger.error(f"Citations 추출 실패: {str(e)}")
            return None

    def _extend_citations(
        self, citations: Optional[dict], criteria_metadata: list[dict[str, Any]]
    ) -> dict:
        """
        Citations에 평가기준 출처 추가

        Args:
            citations: 기존 citations (문서 출처)
            criteria_metadata: 평가기준 메타데이터

        Returns:
            확장된 citations (문서 + 평가기준 출처)
        """
        try:
            result = {"documents": citations or {}, "criteria": []}

            # 평가기준 출처 추가
            for criteria in criteria_metadata:
                result["criteria"].append(
                    {
                        "id": criteria.get("id"),
                        "title": criteria.get("title"),
                        "type": "criteria",
                    }
                )

            return result
        except Exception as e:
            logger.error(f"Citations 확장 실패: {str(e)}")
            return {"documents": citations or {}, "criteria": []}

    async def _get_session(
        self, session_id: int, user_id: int
    ) -> Optional[ChatSession]:
        """
        세션 가져오기 및 권한 확인

        Args:
            session_id: 세션 ID
            user_id: 사용자 ID

        Returns:
            ChatSession 객체
        """
        result = await self.db.execute(
            select(ChatSession).where(
                ChatSession.id == session_id,
                ChatSession.user_id == user_id,
            )
        )
        return result.scalar_one_or_none()

    async def _save_messages(
        self,
        session_id: int,
        question: str,
        answer: str,
        model_name: str,
        citations: Optional[dict] = None,
        used_criteria_ids: Optional[List[int]] = None,
    ) -> None:
        """
        질문과 답변을 ChatMessage로 저장

        Args:
            session_id: 세션 ID
            question: 질문
            answer: 답변
            model_name: 모델 이름
            citations: Citation 정보
            used_criteria_ids: 사용된 평가기준 ID 목록
        """
        import json

        # 사용자 질문 저장
        user_message = ChatMessage(
            session_id=session_id,
            role=MessageRole.USER,
            content=question,
        )
        self.db.add(user_message)

        # 어시스턴트 답변 저장
        assistant_message = ChatMessage(
            session_id=session_id,
            role=MessageRole.ASSISTANT,
            content=answer,
            model_name=model_name,
            citations=citations,
            used_criteria_ids=json.dumps(used_criteria_ids or []),
        )
        self.db.add(assistant_message)

        await self.db.flush()

    def _build_context(
        self,
        system_prompt: str,
        conversation_history: Optional[List[dict]] = None,
    ) -> str:
        context = f"시스템 프롬프트: {system_prompt}"
        if conversation_history:
            context += "\n\n이전 대화:"
            for conv in conversation_history:
                context += (
                    f"\nQ: {conv.get('question', '')}"
                    f"\nA: {conv.get('answer', '')}"
                )
        return context

    async def get_conversation_history(
        self, session_id: int, limit: int = 10
    ) -> List[dict]:
        """
        세션의 대화 히스토리 가져오기

        Args:
            session_id: 세션 ID
            limit: 가져올 메시지 쌍 수 (기본 10)

        Returns:
            대화 히스토리 리스트
        """
        result = await self.db.execute(
            select(ChatMessage)
            .where(ChatMessage.session_id == session_id)
            .order_by(ChatMessage.created_at.asc())
            .limit(limit * 2)  # 질문+답변 쌍
        )
        messages = list(result.scalars().all())

        # 질문-답변 쌍으로 변환
        history = []
        for i in range(0, len(messages), 2):
            if i + 1 < len(messages):
                if (
                    messages[i].role == MessageRole.USER
                    and messages[i + 1].role == MessageRole.ASSISTANT
                ):
                    history.append(
                        {
                            "question": messages[i].content,
                            "answer": messages[i + 1].content,
                        }
                    )

        return history[-limit:]  # 최근 limit개만

    async def create_session(
        self,
        user_id: int,
        title: Optional[str] = None,
        user_type: Optional[str] = None,
        document_id: Optional[str] = None,
        upload_id: Optional[int] = None,
    ) -> ChatSession:
        """
        새 세션 생성

        Args:
            user_id: 사용자 ID
            title: 세션 제목 (선택)
            user_type: 사용자 유형 (1학년, 2학년, 3학년, 4학년, 교사)
            document_id: 문서 대화 세션의 File Search 문서 경로 (선택)
            upload_id: 세션을 만든 시점의 지도안 업로드 ID (선택, #290)

        Returns:
            생성된 ChatSession
        """
        session = ChatSession(
            user_id=user_id,
            title=title,
            user_type=user_type,
            document_id=document_id,
            upload_id=upload_id,
        )
        self.db.add(session)
        await self.db.flush()

        logger.info(
            f"세션 생성: id={session.id}, user_id={user_id}, "
            f"user_type={user_type}"
        )
        return session

    async def get_user_sessions(
        self, user_id: int, limit: int = 20
    ) -> List[ChatSession]:
        """
        사용자의 세션 목록 가져오기

        Args:
            user_id: 사용자 ID
            limit: 가져올 세션 수

        Returns:
            ChatSession 리스트
        """
        result = await self.db.execute(
            select(ChatSession)
            .where(ChatSession.user_id == user_id)
            .order_by(ChatSession.updated_at.desc())
            .limit(limit)
        )
        return list(result.scalars().all())
